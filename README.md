# NotesCTL

![NotesCTL splash screen showing notesctl doctor for a setup summary, notesctl doctor --verbose for the full report, and five recently edited notes](assets/readme/hero.png)

NotesCTL gives you – and your AI agents – full control of Apple Notes. You can read, search, and write notes from Terminal, connect them to Claude, Codex, Grok Build, Antigravity, and other AI apps, and browse your whole library in a Notes workspace inside ChatGPT.

I keep a lot of my work in Apple Notes, and I wanted my agents to work with it the way I do: search across thousands of notes, read them with their checklists, tables, and attachments intact, and make careful edits that I can review before anything is saved. Notes doesn't offer any of this to other apps, so NotesCTL reads the Notes database directly (without ever changing it) and writes through the same frameworks Notes itself uses.

Everything goes through **NotesCTL Capability Host**, a small signed app that holds the macOS permissions. You grant access to that one app, and Terminal, scripts, and AI apps all use it. None of them need permissions of their own.

## Install

You need a Mac running macOS 26 Tahoe or macOS 27 Golden Gate, with Apple Notes set up. NotesCTL is tested on Tahoe 26.2 and Golden Gate 27.0.

**Download (recommended).** On a Mac with Apple silicon, download `NotesCTL-arm64.dmg` from [Releases](https://github.com/viticci/notesctl/releases), open it, and double-click 'Install NotesCTL'. The app opens a short installer in Terminal, then a native setup window for permissions and AI apps. You don't need to type commands, install Xcode or Homebrew, or bring your own Python. If you have a clone of this repo, `git pull && ./install.sh` downloads and installs the same release. The installer never asks for an administrator password, but System Settings may when you turn on Full Disk Access.

**Build it yourself.** This is also the route for Intel Macs. Install Apple's Command Line Tools with `xcode-select --install` and wait for that installer to finish. Then clone the repo and run NotesCTL's installer:

```bash
git clone https://github.com/viticci/notesctl.git
cd notesctl
./install.sh --from-source --add-to-path
~/.local/bin/notesctl onboard
```

Open a new Terminal window to use plain `notesctl`.

`./install.sh --from-source` compiles everything on your Mac and signs it with a certificate that NotesCTL creates for you, without signing in to Apple. It lives in `~/Library/Application Support/NotesCTL Signing`: keep that folder, because future builds need the same certificate to keep your permissions. The drawing features that use PaperKit also need Xcode 27, which the installer finds on its own. [Installation](docs/install.md) covers both routes, updates, and custom locations.

### Permissions

The installer asks for three permissions, all for 'NotesCTL Capability Host':

- **Access to Apple Notes' data** lets NotesCTL read your notes. macOS doesn't prompt for this one, so the installer shows you the exact app to add in System Settings. See below.
- **Automation for Notes** lets NotesCTL ask Notes to create and change notes.
- **Speech Recognition** (optional) transcribes recordings in your notes, on your Mac.

Run `notesctl doctor` in Terminal to check your setup: it shows readiness, permissions, and one fix if you need it. `notesctl doctor --verbose` prints the full report.

**Ready for reads** means the host can read the Notes database. **Fully ready** also requires both tools that write to Notes and all three permissions. If you skip Speech Recognition, you can still read notes. An **unknown** permission means the host couldn't check it. For example, Notes has to be running to check Automation.

If Full Disk Access ever stops working after an update, open System Settings → Privacy & Security → Full Disk Access, turn 'NotesCTL Capability Host' off and on again, and run `notesctl permissions restart-host`. macOS sometimes keeps the switch on while no longer applying it to the updated app. [Permissions](docs/permissions.md) has the details.

### Access to Apple Notes' data

NotesCTL reads one folder, `~/Library/Group Containers/group.com.apple.notes`. You can give 'NotesCTL Capability Host' access to it in two ways, and every command works with either:

- **Choose Folders** (macOS 27.3 and later) grants the Notes folder and nothing else. Add the app with the **+** under the Full Disk Access list (if it's already listed, remove it with **−** first), click **Choose Folders**, then add the Notes folder with the **+** inside the app's sheet. `notesctl doctor` shows `Notes data: Choose Folders (Notes folder)`.
- **Full Disk Access** (any macOS) lets the app read every protected file. On macOS 27.3 and later this is **Bypass System Protections**; before 27.3 it's the only option. `notesctl doctor` shows `Notes data: Full Disk Access`.

[Access to Apple Notes' data](docs/install.md#access-to-apple-notes-data) in the installation guide walks through both with screenshots and shows how to switch.

## Use it in ChatGPT

NotesCTL comes with a plugin for the ChatGPT app on the Mac that turns Apple Notes into a workspace: a sidebar with your accounts, folders, smart folders, and tags, a note list grouped by date, and a reader that shows each note the way Notes does, with headings, checklists, tables, link cards, and images. The installer offers to add it; you can also do it later with `notesctl mcp install codex-plugin`. Then open 'Notes' in ChatGPT's sidebar.

![A note in the NotesCTL workspace in ChatGPT, with its tags, a table, and a checklist](assets/readme/reader.jpg)

It's Apple Notes for power users. A few of the things I like the most:

- **The Library.** A year of your notes as a heatmap (click any day to see what you wrote), plus your pinned notes, what you edited recently, and every checklist that still has open items.
- **Search that understands NotesCTL's query language.** Type `tag:`, `folder:`, `has:image`, `checklist:open`, or `modified:>=2026-09-01`, and the search field turns each filter into a colored chip, with completions from your own tags and folders. Save any search to the sidebar.
- **Edits you review first.** Change a paragraph, add text to the end of a note, move it, or delete it, and NotesCTL shows you exactly what will change – with a word-by-word diff for edits – before anything is written. If the note changed in the meantime, the edit is refused.
- **An inspector for every note.** Its outline, word count, dates, the notes that link to it, and every attachment, which you can save to Downloads.
- **Notes in your conversations.** Attach notes (or a single paragraph) to the conversation, mention a note with @ in the composer, or ask ChatGPT to summarize, connect, or continue the notes you've selected.

![The Library, with a year of notes, pinned notes, and open checklists](assets/readme/library.jpg)

![The gallery, showing notes with attachments](assets/readme/gallery.jpg)

![Query chips and completions in the search field](assets/readme/search.jpg)

![The / menu, which finds notes, folders, tags, and commands](assets/readme/palette.jpg)

Drag notes onto a folder to move them, check off checklist items right in the reader, and press / to jump to any note, folder, or tag. [The ChatGPT plugin guide](docs/codex-plugin.md) has every shortcut.

## Use it from Terminal

List your five most recent notes, read one as Markdown, search with Boolean queries, export to HTML, or create a note from structured blocks:

```bash
notesctl recent --limit 5
notesctl show <id> --markdown
notesctl search -q 'folder:"Work" AND tag:release AND NOT locked'
notesctl search -q 'has:image AND words:>250'
notesctl export --note <id> --export-format html --output note.html
notesctl sync-status --note <id>
echo '{"mode":"create","title":"Review","blocks":[
  {"type":"heading","text":"Highlights"},
  {"type":"checklist","items":["Draft","Publish"]}
]}' | notesctl compose --json
```

![A search by tag, then one note exported as Markdown with its table and checklist](assets/readme/terminal-commands.jpg)

Every read command has `--json`, and every note has a numeric `id`, specific to this Mac, and a Notes UUID. `notes` and `nctl` are short names for the same command. Tab completes commands, folder names, and note IDs once you [turn it on](docs/commands.md#tab-completion). [Everyday commands](docs/everyday.md) walks through reading, searching, exporting, and writing; the [command reference](docs/commands.md) has every flag.

## Use it in Claude and other AI apps

NotesCTL includes an MCP server (MCP, or Model Context Protocol, is the standard AI apps use to call tools), so Claude, Codex, Grok Build, Antigravity, and other AI apps can work with your notes directly. Ask a question in plain language and the answer comes from your library.

![Claude listing recent notes from Apple Notes in a table](assets/readme/claude-recent.jpg)

The installer offers to connect the AI apps it finds on your Mac. To do it yourself, `notesctl mcp install` connects Claude Code, Claude Desktop, Codex, Grok Build (previously Cursor), and Antigravity, if you have them, and `notesctl mcp status` shows which apps are connected.

Results show up in the conversation the way they look in Notes: a table of matching notes, or a note with its headings and a checklist you can check off right there.

![A note with a checklist, read by Claude and summarized below it](assets/readme/claude-note.jpg)

If those results take up too much room, `notesctl config set mcp.widget compact` shrinks each one to a single line and keeps the full view for changes you review. `notesctl config set mcp.widget off` [hides them](docs/mcp.md#shrink-or-hide-the-widget).

AI apps get dedicated tools to search and read notes, create them, add text, check off items, pin, tag, move, delete, attach files, transcribe recordings, and check whether a change has uploaded to iCloud. [Long notes](docs/mcp.md#long-notes) come back in pages, so an app can read a note of any length. Edits, added text, moves, and deletes use the same review step as the ChatGPT workspace. Claude Code gets a native plugin with those tools and a Notes skill, and updating NotesCTL refreshes it.

The server supports the latest MCP revision (2026-07-28). Apps that support it too can load the Notes skill from the server, and keep working while a slow job, such as a long transcription, runs in the background. The server also takes files an app uploads, although Claude can't send them to a private server yet.

To use NotesCTL from your other devices, `notesctl mcp install tailscale` serves the same tools over your private Tailscale network, on port 443 or [another one](docs/mcp.md#another-port). The [MCP guide](docs/mcp.md) has the full tool list and the other apps NotesCTL can connect.

## How it keeps your notes safe

NotesCTL never changes the Notes database directly. Reads open it in read-only mode. Writes go through Notes itself (for simple changes) or through Apple's own NotesShared framework (for everything else), the same code Notes uses when you type.

![Claude previews an edit to a note and waits for a yes before saving it](assets/readme/claude-edit.jpg)

Editing, adding to, moving, or deleting a note takes two steps: a preview that returns a revision (a fingerprint of the note's current state), and an apply that passes that revision back. If the note changed in between, the apply fails and nothing is written. Smaller changes, such as pinning, tagging, or checking off an item, take one step. A reviewed change made through NotesShared returns a receipt, and [`notesctl sync-status --receipt`](docs/commands.md#sync-status-for-one-note) uses it to tell you whether this Mac has uploaded that change to iCloud.

Some features use private Apple frameworks that can change in any macOS update, so `notesctl capabilities` reports what works on your Mac right now. The [safety model](docs/safety.md) explains all of this, including the known limits.

## For agents

Read [SKILL.md](SKILL.md). Prefer the dedicated `notesctl_*` MCP tools when they're connected, preview before every change to an existing note, and read the note back afterwards.

`notesctl_doctor` and `notesctl doctor --json` return the same [setup summary](docs/commands.md#doctor). Check `capabilityHost.ready` for reads and follow `capabilityHost.hint` if present. For the full JSON report, pass `verbose: true` to the tool or run `notesctl doctor --verbose --json`.

## Uninstall

Run `notesctl onboard` and choose 'Uninstall NotesCTL…' from the setup app's menu, or run the uninstaller from Terminal:

```bash
~/"Library/Application Support/NotesCTL/Client/uninstall.sh"
```

It disconnects your AI apps, removes the ChatGPT plugin, stops the Capability Host, and removes the apps, the `notesctl` command, its background services, and your preferences. It keeps your saved Markdown templates, paragraph links, and saved searches, doesn't touch your notes, and doesn't revoke macOS permissions.

## Documentation

- [Installation](docs/install.md) and [Permissions](docs/permissions.md)
- [Everyday commands](docs/everyday.md) and the [command reference](docs/commands.md)
- [The ChatGPT plugin](docs/codex-plugin.md) and the [MCP server](docs/mcp.md)
- [Deep writes](docs/deep-writes.md), [paragraph links](docs/paragraph-links.md), [Markdown templates](docs/markdown-templates.md), and [SVG to Paper](docs/svg-to-paper.md)
- [Safety model](docs/safety.md), [security policy](SECURITY.md), and [architecture](docs/architecture.md)
- [Agent manual](SKILL.md) and [changelog](CHANGELOG.md)
- [Everything else](docs/README.md)

## License

MIT. See [LICENSE](LICENSE). The ChatGPT workspace includes open-source packages; their licenses are in [THIRD_PARTY_LICENSES.txt](notesctl/mcp_assets/THIRD_PARTY_LICENSES.txt).

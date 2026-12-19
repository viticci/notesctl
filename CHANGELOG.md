# Changelog

All notable changes to NotesCTL are recorded here. NotesCTL uses semantic versioning.

## 1.0.0

The first public release.

### Install

- **Install NotesCTL**, a signed and notarized Mac app in `NotesCTL-arm64.dmg`. It opens a short installer in Terminal, then a native setup window that walks you through Full Disk Access, Notes Automation, and Speech Recognition and connects the AI apps you pick. It installs in your home folder and never asks for an administrator password. The setup window, which `notesctl onboard` opens again later, has 'Uninstall NotesCTL…' in its app menu.
- **Build it yourself** with `./install.sh`. It compiles everything on your Mac and signs it with a certificate NotesCTL creates for you, so permissions survive later builds. `--add-to-path` adds `notesctl` to your shell.
- **NotesCTL Capability Host**, the signed app in `~/Applications` that holds the macOS permissions and runs protected work for Terminal, scripts, and AI apps.
- `notesctl doctor` sums up readiness, permissions, and the first thing to fix. `--verbose` prints the full report.
- On macOS 27.3 and later, the host can read notes with a **Choose Folders** grant for the Notes folder alone instead of Full Disk Access. `notesctl doctor` shows which one it has.

### ChatGPT

- **A Notes workspace in the ChatGPT app for Mac**, with a Library view (a year of notes, pinned notes, recent edits, open checklists), Apple Notes' sidebar, list, gallery, and reader, an inspector with each note's outline, backlinks, and files, and a search field that colors NotesCTL's query language as you type and saves searches to the sidebar.
- Markdown exports from the workspace can use any saved template.
- Reviewed edits in the workspace: edit a paragraph with a word-by-word diff, add Markdown to a note, check off items, pin, tag, move (including by dragging to a folder), and delete, each applied only if the note hasn't changed since the preview.
- Attach notes or single paragraphs to a conversation, mention notes with @, and send prompts about selected notes.
- `notesctl mcp install codex-plugin` adds the plugin; the installer offers it too.

### Claude and other AI apps

- A local MCP server with 36 dedicated tools for Claude Code, Claude Desktop, Codex, Grok Build, and other AI apps, plus an optional Tailscale endpoint for your other devices. `notesctl mcp install` connects the apps it finds.
- A native Claude Code plugin with the MCP tools and a Notes skill.
- Results render in the conversation as tables, formatted notes, checklists you can check off, and previews you confirm before a change is saved.
- Support for the 2026-07-28 revision of MCP and three of its extensions, next to the earlier revisions:
  - **Skills.** The server teaches an app how to use NotesCTL, with no plugin needed.
  - **Tasks.** A call that takes longer than 10 seconds continues in the background, and the app can check on it or cancel it.
  - **Files.** An app can send a file with a request, up to 3 MiB inside the call or 64 MiB as an upload to the Tailscale endpoint.
- `notesctl_transcribe_audio` transcribes recordings that Notes hasn't transcribed, on your Mac.

### Terminal

- Read, search, and export Apple Notes with their formatting, tags, links, checklists, tables, attachments, and drawings. Boolean search with fields, facets, dates, and word counts. Export to JSON, Markdown with custom templates, and HTML.
- `notesctl template editor` edits Markdown templates in the browser. Its Template menu opens any template you saved, and `--service-url --template NAME` prints a link that opens one.
- Write notes through Notes itself or Apple's NotesShared framework: create, compose from structured blocks, import Markdown, append and prepend, edit text in place, check items, pin, tag, move, and delete. Changing the text of an existing note, moving it, or deleting it takes a preview and a matching revision. Shared notes take text edits too, and Notes shows the text as yours; moving or deleting one stays in Notes.
- Paragraph and section links, SVG to Paper drawings on macOS 27, and offline transcription of recordings.
- Links to another note that follow its title: `link --mode note --to <uuid>`, or a `noteLink` run inside a `compose` paragraph. `links` lists them, across an account too, and `show`, `show --markdown`, the `blocks` in `show --json`, and exports read each one as the linked note's current title.
- `notesctl help` lists every command; `notesctl help <command>` shows its options, notes, and examples.

### Safety

- NotesCTL never changes the Notes database directly, and never reads, exports, or transcribes a locked note's contents.
- AI apps can read by default and write only through dedicated tools. `notesctl_run` is read-only until you turn on `mcp.run-writes`, file paths must sit inside the folders in `mcp.attach-roots`, and rich link cards, which download a web page, need `mcp.rich-links`.
- The Capability Host runs NotesCTL's own commands and nothing else. The [safety model](docs/safety.md) and [security policy](SECURITY.md) list the known limits.

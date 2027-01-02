# Changelog

All notable changes to NotesCTL are recorded here. NotesCTL uses semantic versioning.

## Unreleased

- `notesctl sync-status --note NOTE` says whether this Mac has uploaded one note to iCloud. A reviewed deep write to one note now returns `syncReceipt`, and `notesctl sync-status --receipt RECEIPT --wait 20` waits up to 20 seconds for that write to upload. AI apps get the same check as `notesctl_sync_status`. The answer comes from this Mac and doesn't show that another device has the change. See [Sync status for one note](docs/commands.md#sync-status-for-one-note). Thanks to @0xdevalias for asking for this (#13).
- `notesctl config set mcp.widget compact` shrinks the widget AI apps show for each tool result to one line, such as "Found 3 notes" or "Created note" with its title. Previews of edits, moves, and deletions keep the full widget. `off` hides the widget, and the tools return the same results. Restart the AI app after changing it. See [Shrink or hide the widget](docs/mcp.md#shrink-or-hide-the-widget). Thanks to @fredcozic for asking for this (#12).
- `import-markdown --line-breaks` chooses what a single newline inside a paragraph becomes: `space` joins the lines, `soft` keeps the break inside the paragraph as Shift-Return does in Notes, and `paragraph` starts a new paragraph for each line. `notesctl_import_markdown` takes the same choice as `line_breaks`. Without it, nothing changes for plain newlines. See [Line breaks](docs/commands.md#line-breaks). Thanks to @marcodegra5 for asking for this (#10).
- A Markdown hard break, two spaces or a backslash at the end of a line, imports as a line break inside the paragraph. Ordinary line breaks made with Shift-Return now survive `show --markdown` and `import-markdown`. Private import split the paragraph there, except in lists, and public import started a new paragraph. Adding Markdown to a note in the ChatGPT workspace reads hard breaks too.
- `notesctl_preview_edit` shows the shape of `operations` in its input schema: selector kinds, `scope`, `match`, styles, replacement shapes, run attributes, and their defaults. Calls that worked before still work. When the text to edit is in the title and not in the body, the `selector_conflict` error says so and names the scope to use. See [Edit operations](docs/mcp.md#edit-operations). Thanks to @marcodegra5 for the suggestion (#9).
- `notesctl_show` returns long notes as valid JSON. A note over 48,000 bytes came back with an empty `result` and cut-off text, which looked like an empty note. Now it leaves out repeated fields such as `blocks` and lists them in `omittedFields`. `format: "markdown"` asks for the text alone, and `offset` reads a very long note page by page. `notesctl_run` shortens `show` and `export --note` the same way. See [Long notes](docs/mcp.md#long-notes). Thanks to @tabuchid for the report (#11).
- From a checkout, `./install.sh` downloads and installs the latest signed release, as RemCTL, MailCTL, and PhotoCTL do. To build the checkout as before, run `./install.sh --from-source`. If you built the NotesCTL you have now, keep using `--from-source`: the release is signed by a different certificate, so switching to it means granting the permissions again, and the installer stops before it does that. Thanks to @alessionossa for asking for this (#7).
- `notesctl mcp install tailscale` stops when Tailscale already shares a folder at `/notesctl`. It replaced the folder.

## 1.3.0

- Tables line up when a title or folder name has emoji, or Chinese, Japanese, or Korean text. Column widths counted characters, and those take two columns in Terminal. Apple's Terminal draws a few emoji narrower or wider than other terminals do, so NotesCTL measures for the one you use. Thanks to @jimmcslim for the report (#5).
- `notesctl completion zsh`, `bash`, or `fish` prints a script that completes commands, flags, folder names, and note IDs with Tab. [Tab completion](docs/commands.md#tab-completion) says how to turn it on. Thanks to @sjoerger for the idea and a first version (#6).
- `notesctl mcp install tailscale --https-port PORT` serves NotesCTL to your other devices on a port other than 443. Later installs and updates keep the port. When you change it, the new address works before the old one goes away. See [Another port](docs/mcp.md#another-port).
- `notesctl mcp install tailscale` stops when Tailscale Funnel makes the port public. It would have put the tools, still behind their token, on the public internet.

## 1.2.0

`~/.local/bin` now holds only commands: `notesctl` and its short names `notes` and `nctl`. NotesCTL's own files (its helpers, library, and private Python) moved out of `~/.local/bin` and `~/.local/share/notesctl` into `~/Library/Application Support/NotesCTL/Client`. Thanks to @alessionossa for asking for this (#3).

You don't have to do anything when you upgrade:

- The command stays where it is, so scripts and AI apps keep working. The older short names `notectl` and `applenotes` stay on a Mac that has them; a new install doesn't add them. A folder you chose for the command stays too.
- Your permissions, settings, templates, and connected apps stay as they are. macOS may ask once more whether `python3.13` can open files on your Desktop, in Documents, or in Downloads, the first time an AI app attaches a file from there by its path. [Permissions](docs/permissions.md#attaching-files-by-path) says when.
- Restart an AI app that was open during the upgrade if its NotesCTL tools stop working.
- The uninstaller is now `~/Library/Application Support/NotesCTL/Client/uninstall.sh`. [Install NotesCTL](docs/install.md#going-back-to-an-earlier-version) also says how to go back to an earlier version.

### Also

- An installer you stop with Control-C, or that something else stops, says so, reports a failure, and leaves the earlier NotesCTL as it was. It could report success.
- The installer stops before it changes anything when `~/.local/bin/notesctl` is some other program. It replaced it. It also leaves a `notes` or `nctl` that belongs to something else; it moved it aside.
- Attaching a file by its path fails after 15 seconds with a clear message when macOS is waiting for you to allow the folder, and changes no note. It waited forever. macOS now asks only about the folder the file is in; it asked about all three in turn.
- The template editor's background service and the setup window are called **NotesCTL Editor** and **NotesCTL Setup** where macOS shows their names, such as the notice that an app can run in the background.
- The uninstaller checks that it can write to every folder before it removes anything. It could remove the apps and then stop.
- The Claude Code and ChatGPT plugins look for `notesctl` in `~/.local/bin`, then `~/bin`, then your `PATH`.
- NotesCTL uses the Codex settings folder that `CODEX_HOME` names. It read `~/.codex` while the `codex` command changed the other folder, so uninstalling could remove another copy's connection there.
- Uninstalling NotesCTL removes its ChatGPT plugin also when the plugin is turned off, or when only its source is still registered in Codex.

## 1.1.2

- Protected commands such as `notesctl recent` work on Intel Macs. They failed because the Python that NotesCTL installs there lacks a time zone function. Thanks to @zirition for the fix (#2).
- Uninstalling NotesCTL leaves its ChatGPT plugin alone when that plugin belongs to another copy of NotesCTL. It was removed too.
- `notesctl mcp uninstall codex` reports `changed: true` after removing the entry through the `codex` command. It said nothing had changed.
- The setup window's menu bar says NotesCTL. It showed the file name `notesctl-permissions`.
- Source builds made with `NOTESCTL_CAPABILITY_PYTHON` start two commands at once reliably. The downloaded app and ordinary source builds were not affected.

## 1.1.1

- `notesctl mcp uninstall --detected` removes nothing when it finds no app. It disconnected everything instead, including the ChatGPT plugin and remote access through Tailscale.
- Uninstalling NotesCTL from Cline or Grok clears every settings file those apps read. An entry in the second file stayed, and NotesCTL still said it was removed.
- Without the `codex` command, uninstalling from Codex says so when the entry is written in a form NotesCTL doesn't edit, and leaves the file alone. It reported success with the entry still there.
- Connecting Codex or Grok works when the path to `notesctl` has an emoji in it. The settings NotesCTL prints for you to paste are valid there too.
- `notesctl doctor` and `notesctl url-handler` ask macOS which app opens `notesctl://` links. They only checked that the app was on your Mac, so they couldn't tell when links had stopped working.

## 1.1.0

### AI apps

- Antigravity is one of the apps NotesCTL connects. Setup and `notesctl mcp install` find it, and one entry covers the Antigravity app and its `agy` command. Installing again keeps what you set for NotesCTL in Antigravity, such as tools you turned off, and `notesctl mcp status` says when NotesCTL is turned off there.
- The MCP guide has steps for the Gemini app for Mac. You add NotesCTL in the app itself, and only accounts that offer local servers can. `notesctl mcp install gemini` is for Gemini CLI, and now says so.

### Markdown export

- Every blank line in a note stays, also in exports that use a template. Export turned several in a row into one and dropped the one before a list.
- Tables are written as Markdown tables without a template too. They showed as `[attachment]`.
- A numbered list that starts at 4 starts at 4, two lists separated by a blank line stay two lists (the second uses `*` or `1)`), and a list nested deeper than its first row stays a list.
- A quote with a blank line in it stays one quote, an empty heading is a blank line instead of a stray `##`, a line of `⸻` is `---`, and text that starts with a tab or four spaces is no longer code.
- Bold, italic, and other marks work next to letters and each other: `**Note**:text` instead of `**Note:**text`, which Markdown shows with its stars.
- `export --no-header` leaves out the ID, folder, and date lines, for a file you want to import again.

### Markdown import

- Private import, which the ChatGPT workspace uses for new notes, reads the marks export writes (`<u>`, `<sup>`, `<sub>`, `<mark>`, and `==highlight==`), turns `---` into Notes' own divider on macOS 27, keeps a numbered list's first number, and keeps formatting inside links (`[**New** post](…)` lost its bold).
- Every blank line under a leading `# Title` stays. All but one were dropped.
- Public import reads `<u>`, starts another list when the marker changes, and says in `warnings` what Notes.app can't keep.
- Adding Markdown to a note in the ChatGPT workspace keeps bold, links, nested lists, and headings, and the preview shows them. They arrived as plain text with their marks. Tables work too, except in a note that holds files or images, where they stay text.

### Also

- `compose` takes `indent` on list items, `start` on numbered lists, and `superscript` on runs.
- HTML export keeps extra blank lines and a numbered list's first number.
- The ChatGPT workspace shows lowered text as lowered. It showed it as raised.
- Adding `notesctl` to Terminal's PATH writes the file your shell reads. In bash it goes in the first of `.bash_profile`, `.bash_login`, and `.profile` that exists: a new `.bash_profile` made bash skip the settings in the other two. In zsh it follows `ZDOTDIR`.
- Uninstalling keeps `~/.local/bin` on your PATH while other commands are still in that folder, and says so. It always took the folder off, so Terminal could stop finding them.

## 1.0.1

- New notes keep their blank lines. Markdown import, including the ChatGPT workspace's, dropped every one, and Notes adds no space of its own, so headings and paragraphs came out packed together. The one exception is a blank line inside a list, which goes because it would restart the numbering.
- `notesctl_create` and `notesctl_add_content` tell AI apps that Notes adds no space between blocks, and name every block type, so apps stop guessing names NotesCTL refuses.
- `compose` keeps blank body blocks at the start. It dropped them, so a note could not begin with a blank line under its title.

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
- Public `append`, `prepend`, and `import-markdown --append-to` go through Notes.app, which rebuilds the whole note. They refuse a note that would lose a checklist, a tag, or anything else, before changing it, and name the `compose` command that keeps it.
- AI apps can read by default and write only through dedicated tools. `notesctl_run` is read-only until you turn on `mcp.run-writes`, file paths must sit inside the folders in `mcp.attach-roots`, and rich link cards, which download a web page, need `mcp.rich-links`.
- The Capability Host runs NotesCTL's own commands and nothing else. The [safety model](docs/safety.md) and [security policy](SECURITY.md) list the known limits.

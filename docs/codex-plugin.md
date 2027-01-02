# NotesCTL in ChatGPT

The NotesCTL plugin turns the ChatGPT app for Mac into an Apple Notes workspace. It works like Notes – a sidebar with your folders, a list of notes grouped by date, and the note itself – with the tools I wanted on top: a query language with live completions, an inspector with each note's outline and backlinks, edits you review before they're saved, and a way to bring notes into a conversation.

Apple Notes stays the source of truth. The workspace reads your notes through NotesCTL Capability Host, the signed app on your Mac that holds NotesCTL's macOS permissions, and every change goes through the same writes as the command line.

![A note in the NotesCTL workspace, with its tags, a table, and a checklist](../assets/readme/reader.jpg)

## Install

You need NotesCTL installed (see [Installation](install.md)) and the ChatGPT app for Mac. The installer's 'AI Apps' step adds the plugin when 'NotesCTL in ChatGPT' is on. To add it later, run:

```bash
notesctl mcp install codex-plugin
```

This installs the plugin that ships inside NotesCTL Capability Host. If Codex was already connected to NotesCTL as a plain MCP server, it removes that connection, so ChatGPT doesn't see NotesCTL twice. [MCP server → The ChatGPT plugin](mcp.md#the-chatgpt-plugin) has the details.

Then quit and reopen ChatGPT, start a new chat, and choose 'Notes' in the sidebar. You can also ask ChatGPT to "open my Notes workspace."

## The workspace

**Library.** The first screen shows your whole collection: how many notes you have and how many you edited this week, a year of activity as a heatmap (switch between new notes and last edits, and click any day to see its notes), your pinned notes, what you edited recently, and every note with a checklist that isn't done yet. The folders and tags you use the most are at the bottom.

![The Library, with a year of notes, pinned notes, and open checklists](../assets/readme/library.jpg)

**Sidebar.** All Notes, Pinned, Edited Today, This Week, Checklists, and Attachments sit above your accounts and folders, which fold like they do in Notes. Smart folders, saved searches, locked notes, and your tags follow. Click a tag to see its notes.

**List and gallery.** Notes are grouped the way Notes groups them: Pinned, Today, Yesterday, Previous 7 Days, and so on, with a preview, the folder, checklist progress, tags, and a thumbnail of the first image. Sort by date edited, date created, or title. The gallery shows the same notes as small pages. Select several notes with ⌘-click or Shift-click to move, attach, or delete them together, and drag notes onto a folder in the sidebar to move them.

![The gallery, showing notes with attachments](../assets/readme/gallery.jpg)

**Reader.** A note looks the way it does in Notes: titles, headings, lists, checklists, block quotes, monospaced text, highlights, tables, link cards, images, scans, drawings, PDFs, and recordings. Links to other notes open in the workspace, and the arrows above the note go back and forward. Check off checklist items right in the note.

**Inspector.** Press ⌘I for the note's outline (click a heading to jump to it), its facts (folder, dates, length, checklist progress, identifier), the notes that link to it and the links it contains, and its attachments, which you can save to Downloads.

![A note open in the reader, with its outline in the inspector](../assets/readme/gallery-inspector.jpg)

## Search

Type in the search field at the top of the list. Plain words search titles and text. NotesCTL's query language is available too, and the field colors each part as you type:

```text
tag:ios27 AND checklist:open
folder:"Work" has:image -tag:archive
modified:>=2026-09-01 words:>500
pinned OR tag:ideas
```

![Query chips and completions in the search field](../assets/readme/search.jpg)

Completions come from your own tags and folders: type `tag:`, `folder:`, `has:`, `checklist:`, `created:`, or `modified:` and pick from the list with Tab. Click the bookmark to save a search to the sidebar. To remove one, point at it and click the ×. The [search reference](commands.md#search) lists every field.

Large searches run in bounded pages. If more notes remain to be searched, the workspace says so. Scroll or click **Load more** to continue, including when the first page has no matches.

## Changing notes

Every change to an existing note is reviewed before it's written. NotesCTL plans the change against the note's current revision and shows you what will happen. If the note changes in the meantime, nothing is written and the sheet tells you to try again.

- **Edit a paragraph.** Point at a paragraph and click the pencil in the margin. After you change it, 'Review edit' shows a word-by-word diff. Notes with images, files, tables, drawings, or link cards can't be edited this way, because NotesCTL can't guard those edits; add text to them instead.
- **Add to a note.** 'Add to this note…' at the bottom of every note takes Markdown: `#` headings, `-` lists, and `- [ ]` checklists become native Notes formatting. End a line with two spaces or a backslash to break the line inside the same paragraph, quote, or list item (not in a checklist item). You can add at the end or insert at the top.
- **Check off items, pin, tag, and move.** Checklist boxes, the pin button, 'Tags…', 'Move to…', and dragging to a folder all work on the real note. Moves are reviewed.
- **Delete.** Deleted notes move to Recently Deleted, after a review.
- **New notes and folders.** 'New Note' opens a composer that takes Markdown, and the + beside an account makes a folder.

## Conversations

The workspace only shares what you choose.

- **Attach notes** with the attach button, the context menu, or the selection bar. They show up as chips in the composer. Point at a paragraph to attach just that paragraph, with a link back to its note.
- **Mention a note** by typing @ in the composer and picking NotesCTL.
- **Ask ChatGPT…** opens a sheet with a few starting prompts (summarize, pull out action items, connect notes, continue in your voice). Edit the prompt, pick this conversation or a new one, and click 'Send'. Nothing is sent before you click. The message holds your prompt and a `notesctl://note/` link for each selected note, never their titles, so a shared note's title can't speak for you.

Right-click any note for the full menu, including 'Export as Markdown', 'Export as HTML', 'Copy Notes link', and 'Open in Notes'. Exports go to your Downloads folder. Once you've saved a [Markdown template](markdown-templates.md), 'Export as Markdown…' asks whether to use one. Templated exports from the workspace leave attachment files out; use `notesctl export --template` with `--output` to copy them.

## Keyboard

| Shortcut | Action |
| --- | --- |
| / | Go to any note, folder, tag, or command, or search every note |
| ⌘I | Show or hide the inspector |
| ↑ / ↓ | Previous or next note |
| ⌘-click, Shift-click | Select several notes |
| ⌘Delete | Delete the selected notes, after a review |
| ⌘Return | Review an edit or addition, or create a new note |
| Escape | Close a menu, clear the selection, or stop editing |

Shortcuts work while the workspace has keyboard focus. Text fields keep their own shortcuts. ChatGPT keeps most ⌘ shortcuts for itself, including ⌘K, ⌘P, ⌘F, ⌘N, ⌘1–9, ⌘[, and ⌘], which is why the workspace uses / instead.

## Settings

Open the plugin's settings in ChatGPT (Plugins → NotesCTL):

- **Default folder** for new notes.
- **Open to**: the Library, All Notes, Pinned, or Edited Today.
- **Note list**: list or gallery. **Row spacing**: comfortable or compact. **Show thumbnails**.
- **Note font**: system, serif (New York), or monospaced.
- **Appearance**: follow ChatGPT, or always light or dark.
- **Refresh interval**: how often the workspace checks for changes, from 15 seconds to 5 minutes.

The `mcp.widget` preference, which [shrinks or hides](mcp.md#shrink-or-hide-the-widget) the result cards NotesCTL tools show in a conversation, doesn't affect the workspace.

## Update and remove

Updating NotesCTL updates the workspace: the installer replaces the Capability Host, which carries the plugin, and refreshes the plugin in ChatGPT if it is enabled. ChatGPT can keep running the old version in an open workspace, so close it and start a new chat. If the sidebar still shows the old version, quit and reopen ChatGPT.

```bash
notesctl mcp uninstall codex-plugin    # remove the plugin; NotesCTL and your notes stay
```

## Troubleshooting

**"NotesCTL isn't ready."** The workspace couldn't reach the Capability Host. Run `notesctl doctor` and follow the repair hint. If you need the full report, run `notesctl doctor --verbose` or ask ChatGPT to call `notesctl_doctor` with `verbose: true`. See [Permissions](permissions.md).

**Notes don't appear after a change in Notes.** The workspace refreshes on its own every minute (see 'Refresh interval'), including the Library cards and every page you've loaded. Press / and choose 'Refresh' to check right away.

**An edit is refused.** The note changed after the preview, or it contains attachments NotesCTL can't guard. Close the sheet and try again, or use 'Add to this note…'.

## For maintainers

The plugin is `.agents/plugins/marketplace.json`, `plugins/notesctl/` (manifest, MCP launch configuration, skills, and icons), `notesctl/mcp/plugin.py` (the plugin's tools), `notesctl/workspace.py` (the read-only queries that run in the Capability Host), and the workspace itself, a React app in `ui/` built into `notesctl/mcp_assets/notesctl-workspace.html`. Users don't need Node; the built file is checked in.

```bash
npm ci --prefix ui
npm run check --prefix ui    # TypeScript
npm test --prefix ui         # unit tests
npm run build --prefix ui    # writes the workspace HTML and the plugin fingerprint
npm run dev --prefix ui      # ui/dev/workspace.html, a demo library for any browser
```

The build also updates `NOTESCTL_PLUGIN_BUILD` in `plugins/notesctl/mcp.json`. That fingerprint covers the workspace HTML and the Python that serves it, so ChatGPT starts a fresh server after an update. If you change `plugin.py`, `workspace.py`, or `notesctl/mcp/server.py` without rebuilding the UI, run `python3 scripts/plugin_fingerprint.py --write`.

### What the plugin adds to the MCP server

The plugin starts the ordinary MCP server, `notesctl mcp serve`, with the first `notesctl` it finds in `~/.local/bin`, `~/bin`, or your `PATH` (`NOTESCTL_BIN_DIR` names another folder). It sets the environment variable `NOTESCTL_PLUGIN=1`, and only then does the server add:

- **The workspace**, an MCP Apps resource named `ui://notesctl/workspace-<build>.html`. The name changes with every build, so ChatGPT never pairs a cached copy with a newer server. The workspace and the plugin tools keep their linkage when `mcp.widget` is `off`.
- **Eleven plugin tools.** Only `open_workspace` is offered to the model. The rest are marked `visibility: ["app"]`: the workspace and ChatGPT's own interface call them.
- **Resources for notes the user attaches or mentions.** `notesctl://note/<UUID>` returns the note's details and up to 64 KiB of Markdown (`truncated` says when it was cut, and [`notesctl_show` reads the rest in pages](mcp.md#long-notes)), in place of the plain server's export. `notesctl://folder/<identifier>` returns a folder or smart folder with its first 50 notes.
- **A settings declaration**, `openai/settings`, that points ChatGPT's plugin settings at `read_settings` and `update_settings`.

It also makes one thing shorter. Codex gives all plugins of this kind 64,000 bytes for their tool definitions, copies the server's instructions into each one, and hides the tools that don't fit without saying so. So in the plugin the server sends one line of instructions, with the full guidance in `plugins/notesctl/skills/notes/SKILL.md`, and leaves text-length limits and the repeated descriptions of `note_id`, `note_uuid`, and `folder_identifier` out of the tool schemas. `notesctl_preview_edit` lists a shorter form of the [edit operations](mcp.md#edit-operations), and the skill explains them. The server still refuses text that is too long. A test keeps the plugin's tools within 32,000 bytes, which leaves room for other plugins such as RemCTL.

| Tool | Called by | What it does |
| --- | --- | --- |
| `open_workspace` | The sidebar, and the model | Opens the workspace, optionally at one note (`identifier`) or view (`view`) |
| `workspace_query` | The workspace | Reads folders, tags, note lists, one note, and thumbnails |
| `search_mentions` | The @ picker in ChatGPT's composer | Finds notes and folders by name |
| `read_settings`, `update_settings` | ChatGPT's plugin settings | Read and save the workspace settings |
| `saved_searches`, `save_search`, `delete_search` | The workspace | List, save (up to 50), and delete saved searches |
| `workspace_mutate` | The workspace | Runs one change through a `notesctl_*` tool |
| `export_notes`, `save_attachment` | The workspace | Save notes (Markdown, with a saved template if you pick one, HTML, or JSON) or one attachment in Downloads |

The workspace reads through a hidden command, `notesctl workspace`, which runs in the Capability Host like `show`. It changes notes only through `workspace_mutate`, which accepts an allowlist of `notesctl_*` preview and write tools, attaches uploaded bytes but never a `mac_path`, and runs each operation ID at most once, so a retried click can't write twice. Files saved in Downloads never replace an existing file. Settings, saved searches, and the operation log live in `~/Library/Application Support/NotesCTL/desktop/`, readable only by you.

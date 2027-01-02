# Local MCP server

MCP (Model Context Protocol) is the open standard AI apps use to find and call tools. NotesCTL includes an MCP server, `notesctl mcp serve`. Connect Claude Code, Claude Desktop, Codex, Grok Build, Antigravity, or another AI app to it, and the app gets 37 Apple Notes tools with typed arguments instead of a command line to learn.

`notesctl mcp install` connects the AI apps on this Mac, `notesctl mcp status` (or just `notesctl mcp`) shows which are connected, and `notesctl mcp probe` tests the server without any app.

You don't start the server yourself: the AI app starts it when it needs NotesCTL. Every tool call runs the same code as `notesctl` in Terminal, so it goes through the **Capability Host**, the small signed app that holds NotesCTL's macOS permissions. The AI app needs no permissions of its own.

```text
AI app  ->  notesctl mcp serve  ->  notesctl <command> --json  ->  Capability Host  ->  Apple Notes
```

The server talks to apps in two ways, called transports:

- **stdio.** An app on this Mac starts the server as a child process, and they exchange JSON-RPC messages (a simple request and response format), one per line, over standard input and output. Nothing listens on the network.
- **Streamable HTTP over Tailscale.** A token-protected HTTPS address that only your own devices can reach. See [Connect your other devices](#connect-your-other-devices-tailscale).

Apps that support MCP Apps, an extension that lets a tool result include a small web view, show results in the [notes widget](#mcp-apps-widget), which you can [shrink or turn off](#shrink-or-hide-the-widget). The NotesCTL plugin for the ChatGPT app for Mac adds a full [workspace](#the-chatgpt-plugin) on top of the same server.

## Connect an AI app

The installer offers to connect the AI apps it finds, and `notesctl onboard` ends with the same step. To connect apps later:

```bash
notesctl mcp install                            # every detected app
notesctl mcp install claude-code codex --yes    # only these, without asking
notesctl mcp install codex-plugin               # the NotesCTL workspace in ChatGPT
notesctl mcp uninstall codex                    # disconnect one app
```

With no names (or `--detected`), `install` connects whichever of Claude Code, Claude Desktop, Codex, Grok Build, and Antigravity it detects. `--all` also reconnects apps connected before, `--yes` skips the confirmation, and `--dry-run` only prints the plan. `--client NAME` also names an app, and `mcp remove` is the same as `mcp uninstall`.

| App (name for `install`) | What `install` does | Afterwards |
| --- | --- | --- |
| Claude Code (`claude-code`) | Installs [the NotesCTL plugin](#the-claude-code-plugin) with `claude plugin`, then removes an older plain MCP entry once the plugin is verified. Without the `claude` command on your `PATH`, it prints the command to run and changes nothing. | Start a new session for the Notes tools and the `notesctl:notes` skill. |
| Claude Desktop and Cowork (`claude-desktop`) | Adds `mcpServers.notesctl` to `~/Library/Application Support/Claude/claude_desktop_config.json` and saves a `.bak` copy. | Quit and reopen Claude Desktop, or pass `--restart-claude`. Cowork uses Desktop's servers. |
| Codex (`codex`) | Runs `codex mcp add notesctl -- <launcher> mcp serve --client codex`. Without the `codex` command, or if it fails, it writes `[mcp_servers.notesctl]` in `~/.codex/config.toml`, or in the folder `CODEX_HOME` names. If the ChatGPT plugin is already installed, it refreshes the plugin instead of adding a second connection. | The Codex CLI, app, and IDE extension share that entry. |
| Grok Build, previously Cursor (`grok-build`) | Opens the app's install link and waits a few seconds for `~/.cursor/mcp.json` to list the server. Grok Build still keeps its settings there. `--write-config` edits that file directly. The old name `cursor` still works. | Click Install in Grok Build. **Customize > MCPs** lists the server. The widget needs this global entry. `grok` in Terminal reads the same file. |
| Antigravity (`antigravity`) | Adds `mcpServers.notesctl` to `~/.gemini/config/mcp_config.json` and saves a `.bak` copy. See [Antigravity](#antigravity). | Restart Antigravity, or start a new `agy` session. |
| ChatGPT app for Mac (`codex-plugin`) | Installs the NotesCTL plugin. A bare `install` skips it. See [The ChatGPT plugin](#the-chatgpt-plugin). | Start a new chat and choose Notes in the sidebar. |
| `vscode`, `zed`, `windsurf`, `gemini`, `lmstudio`, `xcode`, `opencode`, `cline`, `grok` | Merges the entry into that app's config file, in the shape it reads, and saves a `.bak` copy. `gemini` is Gemini CLI. | |
| Hermes | Not handled by `install`. Run `hermes mcp add notesctl --command ~/.local/bin/notesctl --args mcp serve --client hermes`. | See [NotesCTL in Hermes](hermes/README.md). |
| Gemini app for Mac | Not handled by `install`. You [add NotesCTL in the app](#gemini-app-for-mac). | |

`<launcher>` is the full path of the installed `notesctl` command, usually `~/.local/bin/notesctl`. Apps opened from the Dock start servers with a minimal `PATH`, where a bare `notesctl` or `python3` isn't found. The launcher brings its own Python.

For any other MCP app, print an entry and paste it into the app's settings, or merge it into a config file:

```bash
notesctl mcp config --for generic               # --format toml for TOML, --copy to copy it
notesctl mcp install --path ~/app/mcp.json --root-key mcpServers
```

```json
{
  "mcpServers": {
    "notesctl": {
      "command": "/Users/you/.local/bin/notesctl",
      "args": ["mcp", "serve", "--client", "generic"]
    }
  }
}
```

`--for` also takes the names in the `vscode` row and prints that app's own shape; VS Code, Zed, and OpenCode each use different keys. For `grok`, also pass `--format toml`, because its `~/.grok/config.toml` is TOML. `--path` merges into a JSON or TOML file whose servers live under `mcpServers`, `servers`, `context_servers`, `mcp`, or `mcp_servers`.

Every write keeps the file's other settings, and the `env` and other keys you added to the `notesctl` entry. Before it changes a file, NotesCTL saves the old copy as `<file>.bak`, or `.bak.1`, `.bak.2`, and so on, so an earlier backup is never overwritten. A file with comments or trailing commas, such as Zed's `settings.json` or many VS Code files, is never rewritten, because writing it back as plain JSON would drop the comments: `install`, `uninstall`, and `doctor --fix` stop and print the exact entry to paste or remove by hand. If the entry is already there and unchanged, they leave the file alone and succeed.

`uninstall` removes only entries that run this `notesctl`. An entry that points at another copy, such as an older install location, stays with a note; `notesctl mcp doctor --fix` repoints it. With no names, or `--all`, `uninstall` also removes the ChatGPT plugin installed from this copy and stops the Tailscale endpoint. Naming apps, or `--detected`, leaves both alone, and `--detected` removes nothing when no app is found. For an app that reads more than one settings file, such as Cline, it clears each one. TOML also lets you write an entry as dotted keys or on one line; without the `codex` command NotesCTL doesn't edit those, so it stops and names the file. The NotesCTL uninstaller runs `notesctl mcp uninstall --all --yes` first.

### Antigravity

The Antigravity app, its IDE, and its `agy` command read the same file, `~/.gemini/config/mcp_config.json`, so one entry covers them all. The app and the IDE load the tools the next time they start, and `agy` in a new session. In a session that's already open, type `/mcp`. `agy mcp list` shows whether `notesctl` is enabled.

Antigravity saves its own settings for a server in the same entry: `disabled`, `enabledTools`, `disabledTools`, `tools`, and `timeoutSeconds`. Installing again keeps them. If you turned NotesCTL off in Antigravity, it stays off, and `install` and `notesctl mcp status` say how to turn it on. If the entry pointed at a remote server, its address and headers go, because an entry has one connection.

### Gemini app for Mac

`notesctl mcp install` doesn't connect the Gemini app: you add NotesCTL in the app's own settings. (`gemini`, in the table above, is Gemini CLI, a different program.)

Gemini doesn't offer local servers in every account. If the form asks only for a **Server URL**, yours doesn't have them yet, and you can't connect NotesCTL there.

1. In Gemini, open **Settings → Personal Intelligence** and click **Manage** next to **Connected Apps**, or open **Customize → Connectors** in the sidebar. Then click **+ Custom** and choose **Local MCP**.
2. For **Name**, type `NotesCTL`, and add a short **Description**.
3. For **Command**, paste what this prints in Terminal:

   ```bash
   echo "$HOME/.local/bin/notesctl mcp serve --client gemini-app"
   ```

   If you installed NotesCTL somewhere else, the first line of `notesctl mcp status` has the path.

4. Click **Next**, read what Gemini asks you to approve, and connect. If the form says **Couldn't start server**, turn on **Allow full file access**. That lifts Gemini's own file limits for NotesCTL's server. It isn't a macOS permission: the Capability Host still holds the access to Notes' data.

To use it, start a new chat, type `@`, and choose **NotesCTL**. If you don't choose it, Gemini may answer that it can't reach your notes without ever calling NotesCTL.

Gemini also reads Antigravity's `~/.gemini/config/mcp_config.json`, so you may see a second `notesctl` there if Antigravity is connected. Leave that entry in place, because Antigravity uses it.

To disconnect, remove NotesCTL on the same page. `notesctl mcp uninstall` and `notesctl mcp status` don't cover the connection you added in Gemini.

### The Claude Code plugin

`notesctl mcp install claude-code` registers the plugin marketplace inside the Capability Host with Claude Code and installs `notesctl@notesctl-local` for your user. The plugin contains the 37 Notes tools and a Notes skill, and runs the same `notesctl` command as every other app. It adds no hooks, no changes to Claude Code's interface, and no background service.

- **Updates.** Updating NotesCTL refreshes the plugin if it is enabled. A disabled plugin stays disabled until you run `notesctl mcp install claude-code` again. If the refresh fails, the installer prints a retry command, and NotesCTL itself still works.
- **Profiles.** NotesCTL follows `CLAUDE_CONFIG_DIR` when it is set, as the `claude` command does, so it reads and changes the same Claude Code profile.
- **Custom locations.** The plugin runs the first `notesctl` it finds in `~/.local/bin`, `~/bin`, or your `PATH`. When NotesCTL's command isn't in `~/.local/bin`, `install claude-code` adds a plain MCP server with `claude mcp add` instead.
- **Removal.** `notesctl mcp uninstall claude-code` removes the plugin and the `notesctl-local` marketplace through Claude Code's plugin manager and leaves your other plugins alone. It removes them only when the marketplace is this installation's, so a copy of NotesCTL in another location leaves them in place. Without the `claude` command it can remove nothing, so it fails and prints the command to run.

### The ChatGPT plugin

The NotesCTL plugin turns the ChatGPT app for Mac into an Apple Notes workspace. [NotesCTL in ChatGPT](codex-plugin.md) describes the workspace. This section covers how it connects.

```bash
notesctl mcp install codex-plugin
notesctl mcp uninstall codex-plugin
```

A plugin marketplace is a folder that lists plugins Codex can install. The Capability Host carries one, named `notesctl-local`. `install codex-plugin` uses the `codex` command on your `PATH`, or the copy inside the ChatGPT app, to:

1. Register that marketplace with `codex plugin marketplace add`, replacing a `notesctl-local` marketplace from another location.
2. Install the plugin with `codex plugin add notesctl@notesctl-local`.
3. Remove a plain `codex` entry that runs this same `notesctl`. ChatGPT and Codex share `~/.codex`, so keeping both would show every tool twice.

`uninstall codex-plugin` removes the plugin and the marketplace. `notesctl mcp status --json` reports the plugin under `codexPlugin`.

The plugin starts the same server, `notesctl mcp serve`, and adds the workspace and the tools that serve it. The workspace changes notes only through an allowlist of the `notesctl_*` preview and write tools below, attaches uploaded bytes but never a `mac_path`, and runs each operation at most once, so a retried click can't write twice. Files it saves in Downloads never replace an existing file. [NotesCTL in ChatGPT → For maintainers](codex-plugin.md#for-maintainers) lists the plugin's own tools and resources.

In ChatGPT, the `notesctl_*` tools work as in any other app, and their results still show in the [notes widget](#mcp-apps-widget). The [`mcp.widget` preference](#shrink-or-hide-the-widget) applies to those results. It never changes the workspace.

### Check and repair

```bash
notesctl mcp status
notesctl mcp doctor
notesctl mcp doctor --fix
```

`status` reports each app as connected, not connected, not installed, stale launcher, or unreadable config, then the ChatGPT plugin and the Tailscale endpoint. A config is unreadable when it isn't valid JSON or TOML; `install` and `uninstall` then leave that file untouched. A launcher is stale when its path no longer matches the installed `notesctl` (after a reinstall to another location) or its arguments no longer start with `mcp serve --client <app>`. Flags after those, such as `--verbose`, are fine.

`doctor` also starts each configured command exactly as the app would, checks that it answers `initialize`, and shows the end of `~/Library/Logs/Claude/mcp-server-notesctl.log` if it exists. `doctor --fix` first repairs stale launchers: it registers Claude Code again through the `claude` command, and rewrites other apps' entries in place, keeping their `env`, other settings, and added flags. When the Claude Code plugin is available, it installs the plugin and then removes the old `notesctl` entry, even one that runs another installation. `install claude-code` refuses that case and points you to `doctor --fix`.

`notesctl mcp probe` runs the handshake inside the current process, lists the tools, and times one `notesctl_folders` call. `notesctl mcp tools` prints the catalog; `--json` adds the schemas.

Five preferences belong to MCP (see them with `notesctl config list --json`):

- `mcp.run-writes` (default `false`) lets [`notesctl_run`](#notesctl_run) run write commands.
- `mcp.rich-links` (default `false`) lets the content tools write [rich link cards](#notesctl_run), which make this Mac download the linked page.
- `mcp.widget` (default `full`) sets how much of each result the [widget](#shrink-or-hide-the-widget) shows: `full`, `compact`, or `off`.
- `mcp.attach-roots` lists the folders the [attachment tools](#attachments) may read.
- `mcp.installed-clients` records connected apps, so `--all` can reconnect them.

## Connect your other devices (Tailscale)

Tailscale is a private network between your own devices, called a tailnet. When it runs on this Mac, NotesCTL can serve the same tools to Claude Code, Codex, and Claude Desktop on your other devices, without exposing anything to the public internet.

```bash
notesctl mcp install tailscale
```

This does three things:

1. Creates a private token in `~/Library/Application Support/NotesCTL/mcp-http.json` (mode `0600`).
2. Installs a LaunchAgent (a macOS background job), `net.macstories.notesctl.mcp-http`, that runs `notesctl mcp serve --http` on `127.0.0.1:7363`. It starts at login, restarts if it stops, and runs at Interactive priority, because every request is a person waiting on a tool call.
3. Runs `tailscale serve --bg --yes --https=443 --set-path=/notesctl http://127.0.0.1:7363`. Tailscale handles HTTPS with a certificate for your Mac's tailnet name and forwards only tailnet traffic.

The endpoint is `https://<your-mac>.<tailnet>.ts.net/notesctl`. `notesctl mcp config --for tailscale` prints the commands for your other devices, with the token. On another Mac with Claude Code:

```bash
claude mcp add --transport http --scope user notesctl https://<your-mac>.<tailnet>.ts.net/notesctl --header "Authorization: Bearer <token>"
```

With Codex:

```bash
export NOTESCTL_MCP_TOKEN=<token>        # add to ~/.zshrc
codex mcp add notesctl --url https://<your-mac>.<tailnet>.ts.net/notesctl --bearer-token-env-var NOTESCTL_MCP_TOKEN
```

Claude Desktop can't connect to a private address directly, so the printed Claude Desktop entry uses the `mcp-remote` bridge, which needs Node.

Tailscale must be running and signed in on this Mac, with MagicDNS and HTTPS certificates turned on for the tailnet (Tailscale admin console, DNS page); `install tailscale` names whatever is missing. Running it again is safe: it keeps the token, rewrites the LaunchAgent with current settings, and repairs the Serve route.

### Another port

If something else needs port 443 on this Mac's tailnet name, choose another one:

```bash
notesctl mcp install tailscale --https-port 8443
```

The endpoint is then `https://<your-mac>.<tailnet>.ts.net:8443/notesctl`. NotesCTL remembers the port: running `install tailscale` again without the option, or updating NotesCTL, keeps it. To go back, pass `--https-port 443`. `--port` is a different setting, the port on this Mac that Tailscale forwards to.

When you change the port, NotesCTL starts serving the new address and checks it before it removes the old one, and it leaves routes that belong to other programs alone. If the new port doesn't work, the old address stays. Update the address on your other devices afterwards; the token doesn't change.

NotesCTL refuses the port of the [template editor](markdown-templates.md#tailnet-service) (`tailnet.editor-port`), port 9390, which [paragraph links](paragraph-links.md) use, any port that Tailscale Funnel makes public, and any port other than 443 whose main address (`/`) already serves something else.

### Check, rotate, or stop

```bash
notesctl mcp status                   # includes the endpoint state
notesctl mcp token                    # print the token
notesctl mcp token --rotate           # new token; reconnect your devices afterwards
notesctl mcp uninstall tailscale      # stop serving; the token file stays
```

If Tailscale doesn't answer, `uninstall tailscale` fails and changes nothing: the address may still be served, so NotesCTL keeps its settings. Open Tailscale and run it again. If you deleted Tailscale, delete `~/Library/Application Support/NotesCTL/mcp-http.json` first. The NotesCTL uninstaller stops at the same point, before it removes anything.

`notesctl mcp doctor` fails when the endpoint is set up but not serving. Updating NotesCTL restarts the endpoint service so it runs the new code.

Security:

- Every MCP request needs `Authorization: Bearer <token>`, or it gets 401 before its body is read. The endpoint can do everything the tools can, including writes, so keep the token on devices you own and rotate it if it leaks. `notesctl_run` keeps its `mcp.run-writes` rule.
- The `Origin` and `Host` headers must name loopback or your Mac's Tailscale name or address, which stops web pages from reaching the server through DNS rebinding. Opaque (`null`), malformed, and repeated origins are refused, on the health check too.
- The server listens on loopback only and refuses any other address. Tailscale provides HTTPS and the network boundary.
- `GET /health` answers without a token and reveals only the server name, version, transport, and protocol versions.
- At most 16 requests run at once; more get 503. Headers and short bodies each have a five-second read deadline; a longer body gets more time for its size, about 105 seconds at most. Ambiguous or chunked framing is refused.
- A [file upload](#file-uploads) needs the token too, and goes only to an address the server made for that one call. It must have exactly the announced size, at most 64 MiB. It is dropped after 30 seconds without data, or after 15 minutes. At most 16 uploads can wait at once, each in a temporary file that has no name on disk. One that is never used is deleted after an hour, or when the server stops.
- The endpoint file is replaced atomically, and a damaged one stops setup instead of losing its token.

## Tools

Read tools return the same JSON as `notesctl <command> --json`. Note rows carry the numeric `id`, the note UUID as `identifier`, and `folderIdentifier`. Read tools take the `id` or the UUID as `note_id`. Tools that change an existing note take the UUID as `note_uuid` plus the note's exact `folder_identifier`, and refuse to run if the note has moved to another folder.

Call `notesctl_doctor` with no arguments for the setup summary. In `result`, check `capabilityHost.ready` for reads and `capabilityHost.fullReady` for both helpers and all permissions. A null permission means unknown. Follow `capabilityHost.hint` if present. Pass `{"verbose":true}` for the full report, including raw permission states and helper versions.

| Tool | Arguments | Runs |
| --- | --- | --- |
| `notesctl_doctor` | `verbose` (optional, true for full diagnostics) | [`doctor`](commands.md#doctor) |
| `notesctl_capabilities` | none | `capabilities` |
| `notesctl_accounts` | none | `accounts` |
| `notesctl_folders` | none | `folders --tree` |
| `notesctl_tags` | none | `tags` |
| `notesctl_search` | `query`, `limit` (1 to 250, default 25), `scan_limit`, `folder`, `account` | `search --query=QUERY ...`, always in the query language |
| `notesctl_recent` | `limit`, `folder`, and `since` or `changed_after` | `recent ...` |
| `notesctl_show` | `note_id`, `format` (`full` or `markdown`), `offset` | `show ID`; see [Long notes](#long-notes) |
| `notesctl_attachments` | `note_id`, `first_image` | `attachments --note-id ID` |
| `notesctl_links` | `note_id`, `account`, `folder`, `include_inline` | `links ...` |
| `notesctl_table` | `note_id` | `table ID` |
| `notesctl_transcribe` | `note_id` | `transcribe ID --stored`: the transcript Notes already saved |
| `notesctl_transcribe_audio` | `note_id`, `locale` (default `en-US`) | [`transcribe ID --locale=...`](#transcription): a new transcript, made on this Mac |
| `notesctl_open_link` | `note_id` | `open ID`: the `applenotes://` link, without opening Notes |
| `notesctl_sync_status` | `note_id` or `receipt`, `wait` (0 to 30) | [`sync-status --note ID` or `--receipt R`](#sync-status) |
| `notesctl_create` | `title`, `blocks`, `folder`, `account` | `compose --mode create ...` |
| `notesctl_preview_add_content` | `note_uuid`, `folder_identifier`, `position`, `blocks`, `preserve_attachments` | `compose --mode append\|prepend ... --dry-run` |
| `notesctl_add_content` | the same without `preserve_attachments`, plus `revision_before` | `compose ... --if-revision R` |
| `notesctl_attach_file` | `note_uuid`, `folder_identifier`, [one file](#attachments), `filename`, `uti` | `--private attach --id UUID --file COPY ...` |
| `notesctl_create_with_attachment` | `title`, `folder`, [one file](#attachments), `filename`, `uti` | `--private attach --title T --file COPY ...` |
| `notesctl_import_markdown` | `markdown`, `title`, `folder`, `private`, `line_breaks` | `import-markdown --text=...`. Pass `private: true` for native checklists and a note UUID in the result; without it, Notes.app writes the note and task items become plain ☐ text. `line_breaks` (`space`, `soft`, or `paragraph`) is [`--line-breaks`](commands.md#line-breaks). Without it, `private: true` uses `space` and Notes.app uses `paragraph`. |
| `notesctl_move` | `note_id`, `folder`, `folder_identifier`, `private`, `dry_run`, `revision_before` | `move ... --dry-run`, then `--if-revision R`. A UUID uses the private route; an `x-coredata` Automation ID uses Notes.app. |
| `notesctl_mkfolder` | `name`, `account`, `parent`, `private` | `mkfolder ...` |
| `notesctl_preview_edit` | `note_uuid`, `folder_identifier`, [`operations`](#edit-operations) | `--private edit UUID ... --dry-run` |
| `notesctl_apply_edit` | the same plus `revision_before` | `--private edit UUID ... --if-revision R` |
| `notesctl_add_tags` | `note_uuid`, `folder_identifier`, `tags` | `--private add-tag ...` |
| `notesctl_remove_tags` | `note_uuid`, `folder_identifier`, `tags` | `--private remove-tag ...` |
| `notesctl_checklist_add` | `note_uuid`, `folder_identifier`, `items`, `checked` | `--private checklist ...` |
| `notesctl_check` | `note_uuid`, `folder_identifier`, `index` (with optional `expected_text`) or `match` | `--private check ...` |
| `notesctl_uncheck` | `note_uuid`, `folder_identifier`, `index` (with optional `expected_text`) or `match` | `--private uncheck ...` |
| `notesctl_pin` | `note_uuid`, `folder_identifier` | `--private pin ...` |
| `notesctl_unpin` | `note_uuid`, `folder_identifier` | `--private unpin ...` |
| `notesctl_preview_trash` | `note_uuid`, `folder_identifier` | `--private delete UUID --dry-run` |
| `notesctl_trash` | the same plus `revision_before` | `--private delete UUID --if-revision R` |
| `notesctl_preview_batch` | `operation` (`move` or `trash`), `notes`, `folder` for a move | `--private batch move\|delete --items ... --dry-run` |
| `notesctl_apply_batch` | `operation`, `items` from the preview, `folder` for a move | `--private batch move\|delete --items ...` |
| `notesctl_run` | `args` (exact argv items), optional `stdin` | that command |

Titles, folder names, tags, checklist items, and match strings that start with `-` are passed as values, never read as command options.

### Two-step writes

Changing an existing note takes a preview and an apply. `notesctl_preview_edit`, `notesctl_preview_add_content`, `notesctl_preview_trash`, and `notesctl_preview_batch` check the request against the live note, return `revisionBefore` (a fingerprint of the note's current state) or reviewed `items`, and change nothing. `notesctl_apply_edit`, `notesctl_add_content`, `notesctl_trash`, and `notesctl_apply_batch` need that value unchanged, with the same operations or blocks and `folder_identifier`. If the note changed in between, the apply is refused and the agent previews again. `notesctl_move` works the same way: first with `dry_run`, then with `revision_before`.

Creating notes and folders, importing Markdown, attaching a file, tags, checklists, and pins take one call.

The edit preview refuses a note that holds an image, file, link card, table, or drawing with `unsupported_note`, because its revision covers the note's text, not those attachments. Tags, mentions, note links, and dividers don't count, but adding or renaming a tag changes `revisionBefore`. Trash previews (`notesctl_preview_trash` and `notesctl_preview_batch` with `operation: "trash"`) use a revision that also fingerprints supported attachments, so they accept those notes.

Other refusals use the same code, and the error's `message` says which: an edit or added content on a Quick Note or a view-only shared note, a move or trash of a shared note, or a move into a shared folder or another account. Do those in Notes.

To add text to a note with attachments, call `notesctl_preview_add_content` with `preserve_attachments: true`. It takes text blocks only (no divider, link, table, or attachment blocks), and it also freezes every existing attachment: identity, order, relationships, metadata, table data, and stored bytes. Its `revisionBefore` starts with `attachments-v1:` and carries both the note revision and the attachment snapshot; pass it unchanged, like any other. The apply is refused with `revision_conflict` if the text changed or `attachment_conflict` if an attachment changed. After saving, the helper reads the note back and checks the new text and every attachment; the result reports `attachmentsPreserved`, `preservedAttachmentCount`, and `revisionAfter`. An attachment whose file isn't on this Mac yet fails the preview with `unsupported_note`.

### Edit operations

`notesctl_preview_edit` describes the shape of `operations` in its input schema, so a model can see the fields, the allowed values, and the defaults. `notesctl mcp tools --json` prints it.

| Field | Values | Default |
| --- | --- | --- |
| `op` | `replace`, `insert_after` | `replace` |
| `expectedCount` | The exact number of matches, 1 to 10,000 | `1` |
| `id` | An optional unique label | none |
| `selector.kind` | `text`; `blank` (an empty paragraph of a style); `styled` (any paragraph of a style, `insert_after` only) | required |
| `selector.text` | `text` kind: the literal, inside one paragraph | required for `text` |
| `selector.scope` | `text` kind: `body`, `title`, `all` | `body` |
| `selector.match` | `text` kind: `substring`, `equals` | `substring` |
| `selector.style` | `blank` and `styled` kinds: `heading`, `subheading`, `checklist`, `bulleted`, `dashed`, `numbered` | required for those kinds |
| `selector.occurrence` | Act on only the Nth match | every match |
| `replacement` | Exactly one of `text`, `runs`, `blocks` | required |
| A run | `text`, `bold`, `italic`, `underline`, `strikethrough`, `highlight` (`Blue`, `Mint`, `Orange`, `Pink`, `Purple`), `color` (`#RRGGBB`), `link`, `superscript` (`1` or `-1`) | plain text |

```json
[{"op": "replace",
  "selector": {"kind": "text", "text": "Draft", "scope": "body", "match": "equals"},
  "replacement": {"runs": [{"text": "Final", "bold": true, "highlight": "Mint"}]},
  "expectedCount": 1},
 {"op": "insert_after",
  "selector": {"kind": "styled", "style": "heading", "occurrence": 1},
  "replacement": {"blocks": [{"type": "body", "text": "Reviewed on Friday."}]},
  "expectedCount": 2}]
```

The rules are those of [`edit`](commands.md#generalized-in-place-editing). The schema only describes them, in a plain form every supported app reads: one object for all selector kinds, with no `oneOf`. NotesCTL checks each operation itself and answers a mistake with `invalid_request`, so every call that worked before still does, including a bare string as a run or block. The `attachment` selector isn't listed, because a guarded edit always refuses it. `notesctl_apply_edit` lists a shorter form, since it repeats the preview's operations.

When a text selector finds nothing in the body but the text is in the title, the `selector_conflict` message says so and names the scope to use: `Use scope "title" or "all"`. A style that isn't allowed gets the list of allowed ones.

### Attachments

`notesctl_attach_file` adds one file to the end of an existing note, if it is still in `folder_identifier`, and leaves the rest of the note alone. `notesctl_create_with_attachment` creates a note titled `title`, optionally in `folder`, holding one file, in a single save.

Each call names its file in exactly one way:

- `mac_path` is the full path of a file already on the Mac that runs NotesCTL, never a path on the app's own device. It must sit inside a folder listed in `mcp.attach-roots` (default `~/Desktop`, `~/Documents`, and `~/Downloads`), outside hidden files and folders, must not be a symbolic link, and can be at most 64 MiB. Links in parent folders are resolved first, so they can't lead outside those folders.
- `data_base64` is the file's bytes, typed into the call by the model, at most 3 MiB decoded. It needs `filename`, with the extension.
- `file` is a file the AI app sends itself, so the model never handles its bytes: up to 3 MiB, or 64 MiB over the Tailscale endpoint. Apps that support [file uploads](#file-uploads) see it in place of `data_base64`.

```bash
notesctl config set mcp.attach-roots "~/Desktop,~/Documents,~/Downloads,~/Pictures/Scans"
```

The server copies the bytes once into a private temporary file (mode `0600`), and only that copy reaches the Capability Host, as an open file. A file that changes while it is read is refused. A refused `mac_path` or `data_base64` is a `-32602` error, and a `file` that can't be used is a result with `isError: true`. Either way, nothing reaches Notes. The copy is deleted when the call ends; if the server is killed first, a later attachment deletes it once it is a day old. `uti` optionally names the file type, such as `com.adobe.pdf`; otherwise Notes infers it from the filename.

After saving, the native helper reopens the note and checks the attachment's place in it, its owner, type, filename, size, and SHA-256. The result has the note `identifier`, `attachmentIdentifier`, `typeUTI`, `filename`, `fileSize`, and `sha256`. If that check fails after the save, the call fails with `indeterminate: true` and still returns both identifiers. For `notesctl_create_with_attachment` that means the note exists: inspect it with `notesctl_show`, because a retry would create a second note.

### Batch moves and trash

`notesctl_preview_batch` plans moving up to 100 notes into one folder (`operation: "move"` with the destination's exact `folder` identifier) or into Recently Deleted (`operation: "trash"`). Each entry in `notes` is `{identifier, folderIdentifier}`, copied from read results. Malformed or repeated UUIDs, missing folder identifiers, and a `folder` on a trash batch are refused before anything runs. The preview returns a result per note, plus `items`: the notes it could plan, each with its `ifRevision`. A note it couldn't plan is reported and left out of `items`. The call then returns `isError: true` with `status: "partial"`, but `items` is still valid for the other notes.

`notesctl_apply_batch` takes that `items` array unchanged, with the same `operation` and `folder`. Confirm with the user first. Notes are handled one at a time, and the batch is not atomic (`atomic: false`). Each note gets a receipt:

- `updated` for a move (`ok` when the note was already in that folder), or `deleted` for a trash: written and verified, including its folder and attachments.
- `error` with `revision_conflict`, `scope_conflict`, `unsupported_note`, or a similar code: nothing written for that note. The batch continues.
- `error` with `indeterminate: true`: the outcome is unknown, for example because the helper crashed after saving. The batch stops.
- `skipped` with `prior_item_indeterminate` or `batch_deadline`: never attempted.

The report's `status` is `completed` only when every note succeeded, otherwise `partial`, with `succeeded`, `failed`, and `skipped` counts. Nothing is retried automatically. Inspect an indeterminate note before you preview the rest again.

### Paging through changes

`notesctl_recent` with `since` lists the newest notes first, which suits browsing, not syncing: a full page has to be retried with a larger `limit`. To read every change, pass `changed_after: "start"`, then the `changeCursor` of each page's last row. Rows come oldest first, by exact modification time and then row ID, so in an unchanged library no note is skipped or repeated, whatever the `limit`. An empty page means you're caught up; keep the last cursor for next time.

- The bound is exclusive. `changed_after` also accepts a `modifiedCheckpoint` or an ISO date, which leave out every note modified at exactly that time.
- `folder` filters rows but not the cursor, which is a position in the whole library. A note moved into the folder appears only if it was modified after the cursor.
- Recently Deleted is left out, and a deletion is never reported as a change. Find deletions by comparing identifiers.
- A malformed cursor is an error. Pass `changeCursor` unchanged.
- A device that was offline can later sync a change dated before your cursor. The cursor is a position in this Mac's library, not proof that iCloud finished syncing.

### Long notes

`notesctl_show` always returns a note as valid JSON. A note whose JSON is over 48,000 bytes loses the fields that repeat its text or derive from it, one at a time until it fits: `decodedStrings`, `body`, `blocks`, `tokenRuns`, `links`, `attachments`, and `firstImage`. The identifiers, the note's details, and `markdown` stay, and `omittedFields` lists what was left out. `notesctl_links` and `notesctl_attachments` still return those lists. Without `blocks` there are no checklist indexes, so check an item off with `match`.

Pass `format: "markdown"` to get only the identifiers, the details (title, folder, account, dates, counts, and tags), and `markdown`, whatever the note's size. `format: "full"` is the default.

When the text alone is too long, `markdown` holds the first page and `page` says where it sits:

```json
{"identifier": "0A1B2C3D-0000-4000-8000-000000000042", "title": "Field Journal",
 "markdown": "# Field Journal\n\n...", "omittedFields": ["decodedStrings", "body", "blocks"],
 "page": {"offset": 0, "nextOffset": 46120, "totalLength": 102384}}
```

Call `notesctl_show` again with `offset` set to `page.nextOffset` until `nextOffset` is `null`. Offsets count characters of `markdown`, a page ends at a line break when one is near, and joining the pages gives the whole text. A call with `offset` returns the Markdown-only fields. If `modifiedCheckpoint` changed between pages, the note changed: start again. These results have `truncated: false`, because `result` is complete JSON.

`notesctl_run` with `show`, or with `export --note`, shortens a long note the same way. When the text itself is cut, `hint` points to `notesctl_show` for the rest, and a Markdown or HTML export has `clipped: true`. An export of several notes is clipped like any other result.

### Sync status

`notesctl_sync_status` says whether this Mac has uploaded a note to iCloud. Pass `note_id` for a note, or `receipt` for one write. `notesctl_apply_edit`, `notesctl_add_content`, `notesctl_trash`, and `notesctl_move` with a UUID and `revision_before` return that receipt as `syncReceipt` when they save a change. Batch results and one-step writes have none, so use `note_id` for those.

```json
{"receipt": "<syncReceipt>", "wait": 20}
```

`state` is `saved_locally` (the account doesn't sync with iCloud), `pending`, `upload_observed`, or `unknown`, and `reason` says why. `upload_observed` is what this Mac recorded. It doesn't show that another device has the change. `unknown` with `content_changed` means the note changed after that write.

`wait` holds the call for up to 30 seconds while the state is `pending`. If it is still pending then, the call succeeds with `timedOut: true`. Other NotesCTL calls wait meanwhile, even if this call is cancelled. The tool never opens Notes or starts a sync. [Sync status for one note](commands.md#sync-status-for-one-note) lists every field and reason. For the whole library's counters, call `notesctl_run` with `["sync-status"]`.

### Checklists

`notesctl_show` stamps each checklist item with its `index`, the note's `identifier`, and `folderIdentifier`: exactly what `notesctl_check` and `notesctl_uncheck` take as `index`, `note_uuid`, and `folder_identifier`. The index is the item's 0-based position among all checklist items in the note, in document order, empty items included. An empty item keeps its number but gets no stamp, so the widget shows it without a Check button. `match` picks an item by text instead: the item whose whole text equals it, ignoring case, or else the one item that contains it. Pass the item's text as `expected_text` with `index`: if the note changed and that position now holds a different item, the write is refused with `conflict` instead of checking the wrong one. The widget and the ChatGPT workspace always send it.

### Transcription

`notesctl_transcribe` returns the transcript Notes already saved, at once. When Notes has none, `notesctl_transcribe_audio` runs speech recognition on every recording in the note. Audio never leaves this Mac, and nothing is saved to the note. It needs macOS 26 and the Speech Recognition permission, and the first use of a language may download Apple's speech model.

A long recording takes minutes. The Capability Host runs one command at a time, so other NotesCTL calls wait until it ends. A command from another app or Terminal waits up to 45 seconds, then gets `broker_busy` and has changed nothing. An app with the [Tasks extension](#long-running-calls) gets a task it can check or cancel. Cancelling the task or the call itself stops the transcription, and so does closing an app that runs the server on this Mac. It stops on its own after 15 minutes.

### notesctl_run

`notesctl_run` runs any other notesctl command from exact argv items, with no shell, and adds `--json`. It parses the argv the way the CLI does, so a global option such as `--format` can't hide the command. These read-only commands always work: `accounts`, `attachments`, `capabilities`, `default-location`, `doctor`, `drawing`, `export`, `fetch-attachment`, `folder-tree`, `folders`, `help`, `links`, `locked`, `notes`, `open`, `paper`, `pinned`, `quick-notes`, `recent`, `search`, `selection`, `show`, `smart-folders`, `stats`, `sync-status`, `table`, `tags`, `transcribe`, `trash`, and `url-handler`.

`transcribe` runs only with `--stored`, which returns the text Notes already saved. To make a new transcript, use [`notesctl_transcribe_audio`](#transcription), which can be stopped. `locked` leaves out password hints. `completion` is refused: its script is for your shell.

Every other command, including `reveal` (which drives Notes.app), live `transcribe`, and the options that write files or open Notes (`export --output` or `--assets-dir`, `attachments --export-dir`, `paper --png`, `--from-svg`, or `--drawing-json`, and `open --launch`) need the preference. An option counts as given even when its value is empty, so `--output=` needs it too.

```bash
notesctl config set mcp.run-writes true
```

Turning it on lets `notesctl_run` change notes, within these limits:

- It refuses `attach`, `completion`, `config`, `delete`, `edit`, `mcp`, `onboard`, `paragraph-link`, `permissions`, `rmfolder`, `smart-folder`, `template`, `workspace`, and `batch` without `--dry-run`. Those belong to a dedicated tool or to Terminal: setup, services, permissions, and preferences stay out of MCP by design.
- Every write keeps its revision guard. `--unguarded` and `checklist --replace` are refused.
- It reads no local files into notes, except `paper --from-svg` and `paper --drawing-json`, whose file must be inside `mcp.attach-roots`. `compose --file PATH` and `import-markdown --file PATH` are refused; send the document as standard input with `--file -`. Compose blocks, from `--blocks` or standard input, follow the same rules as the content tools below.
- Rich links need the `mcp.rich-links` preference too, so `link` in its default `--mode rich` is refused while it's off; `--mode hyperlink`, `raw`, and `note` still work.

Some options name a file or folder on this Mac: `export --output`, `--assets-dir`, and `--template-file`; `attachments --export-dir`; and `paper --png`, `--from-svg`, `--drawing-json`, and `--analyze-svg`. With or without the preference, each must be an absolute path inside a folder listed in `mcp.attach-roots`, and may appear once. A folder option (`--assets-dir`, `--export-dir`) may name a listed folder itself. `--template-file -` reads the template from standard input and needs no folder.

The preference affects only `notesctl_run`; the dedicated write tools always work.

The content tools (`notesctl_create` and the add-content and edit tools) refuse attachment blocks and any `file`, `filePath`, `pasteboard`, or `fromPasteboard` key, at any depth, before anything reads a file or the clipboard. Files go through the attachment tools and their rules.

A link block without `linkMode` is written as a plain link, with the URL as its text unless you give one. `linkMode: "rich"` makes this Mac download the page to build a preview card, so a model could use it to send note text to a web server in the URL, or to read pages on your local network. The content tools refuse it unless the `mcp.rich-links` preference is on. Even then, the page must be on a public web address: NotesCTL refuses IP addresses, `localhost`, one-word names, and `.local`, `.localhost`, `.internal`, `.home.arpa`, and `.ts.net` names. A public name that points or redirects to a private address still gets through, so leave the preference off unless you need cards from AI apps.

### Results

Every tool returns `structuredContent` with these keys:

| Key | Meaning |
| --- | --- |
| `tool` | The tool name. |
| `exitCode` | The CLI's exit status. |
| `succeeded` | `exitCode == 0`. |
| `result` | The CLI's JSON output. |
| `stdout` | Empty when `result` holds the output; otherwise the raw text (output that wasn't JSON) or the clipped JSON (output that was too large). |
| `stderr` | The CLI's error output, clipped to 16,000 bytes. |
| `durationSeconds` | How long the command took. |
| `truncated` | `true` when `stdout` or `stderr` was clipped. |

When the widget is linked, `structuredContent` also carries `profile` and `ui`, for apps that drop `_meta`. With [`mcp.widget` off](#shrink-or-hide-the-widget), both are left out. The text content repeats the same JSON for apps that ignore structured results.

Results are clipped above 48,000 bytes, except [one long note](#long-notes), which stays valid JSON. A clipped result has `truncated: true`, an empty `result`, and the cut-off JSON in `stdout`: don't parse it, ask for less with a smaller `limit`, a `folder`, or one note. The two batch tools and `notesctl_transcribe_audio` allow 128,000 bytes, so a 100-note preview reaches the apply call whole and a long transcript isn't cut. A command whose output is too large for the Capability Host to return at all fails with `broker_output_too_large`; narrow the request the same way.

`notesctl_show`, `notesctl_attach_file`, and `notesctl_create_with_attachment` remove local file paths before the size check, so neither a shortened note nor clipped text contains them. `notesctl_attachments` does list paths: keep them on this Mac, and don't pass them to a browser or another tool.

A tool that ran and failed returns `isError: true`, with the CLI's error in `result` or `stderr`. An unknown tool or invalid arguments is a JSON-RPC error (`-32602`) that never reaches the CLI. Typed arguments also accept whole numbers and booleans written as text, such as `"3"` or `"true"`, because widget actions and some models send them that way.

### Prompts, resources, and completions

- **Prompts:** `triage-recent`, `summarize-note`, and `compose-note`.
- **Resources:** `notesctl://folders` (the folder tree), `notesctl://doctor` (the full `doctor --verbose` report, even when a check fails), and the template `notesctl://note/{uuid}` (one note as a Markdown export in JSON). A note that doesn't exist is `Resource not found` (`-32602`), like any unknown address; a failed command is `-32603`.
- **Skill:** for 2026-07-28 clients, the [Skills extension](https://modelcontextprotocol.io/extensions/skills/overview) serves one skill, `notes`, at `skill://notes/SKILL.md`: how to use these tools, including two-step writes and attachments. It is the same text as the Claude Code plugin's Notes skill. Claude Code lists it as `notesctl:notes`.
- **Completions:** `completion/complete` suggests up to 100 matching names and identifiers for `folder`, `parent`, `account`, `tag`, and `tags`.

Resources and completions read up to 4 MiB of command output, so a large folder tree isn't clipped. A larger resource fails with `-32603` instead of returning broken JSON.

## Protocol support

The server speaks two eras of MCP at once, following the [2026-07-28 versioning rules](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning):

- **Modern (2026-07-28).** Every request carries `_meta["io.modelcontextprotocol/protocolVersion"]` and `_meta["io.modelcontextprotocol/clientCapabilities"]`. `server/discover` returns the version, capabilities, and instructions, and declares the Skills, Tasks, and Files extensions. Every result has `resultType: "complete"` (or `"task"` or `"input_required"`, described below) and `_meta["io.modelcontextprotocol/serverInfo"]`; the list methods, `server/discover`, `skills/get`, and reading the skill add `ttlMs: 3600000` and `cacheScope: "public"`. Other `resources/read` results carry `ttlMs: 0` and `cacheScope: "private"`, because notes change at any time. `skills/get` or `resources/read` of a skill that isn't served gets `-32602`. A `_meta` naming another version gets `-32022` with the supported list, one without `clientCapabilities` gets `-32602`, and a modern `initialize` gets `-32601`.
- **Legacy (2025-11-25, 2025-06-18, 2025-03-26, 2024-11-05).** `initialize` echoes a version from this list and answers `2025-11-25` for anything else. JSON-RPC batches work with 2025-03-26 and 2024-11-05 only. These sessions see none of those three extensions: `skills/*` and `tasks/*` get `-32601`.
- `serverInfo` names the server, its version, and its website. `server/discover`, and an `initialize` that settles on 2025-11-25, add a 64 × 64 PNG icon for apps that show one. Older versions don't get the icon, because some libraries from that time refuse a connection that has one.
- A `server/discover` without `_meta` gets `-32601`, which tells a client that speaks both eras to fall back to `initialize`.

Over stdio, `initialize`, `ping`, `server/discover`, the list methods, `prompts/get`, `skills/get`, and `tasks/*` are answered right away, even while tools run. Requests that run a command (tool calls, resource reads, and completions) wait in a queue of at most 32; more get `-32000` (server busy). Commands run one at a time. `notifications/cancelled` drops the request it names: a queued tool call never runs, a running transcription stops, any other running command finishes, and none gets a response. The server exits when standard input closes.

**Streamable HTTP** (`notesctl mcp serve --http`) supports both eras too. Modern requests repeat the version, method, and tool name, resource address, or task ID in the `MCP-Protocol-Version`, `Mcp-Method`, and `Mcp-Name` headers; a header that disagrees with the body gets `-32020`. `skills/list` and `skills/get` need no `Mcp-Name`; reading the skill names its URI there, like any resource. Legacy clients get an `Mcp-Session-Id` from `initialize`, and `DELETE` with that ID ends the session. A modern client cancels a request by closing its connection, and a legacy one by `notifications/cancelled` inside its session; the effect is the same as over stdio. `GET` on `/` or a path ending in `/health` returns the health check, without a token; any other `GET` returns 405, because the server never starts a stream. `PUT` takes a [file upload](#file-uploads). Any path works, so the Tailscale mount at `/notesctl` needs no rewriting.

Both transports limit a request to 5 MiB, which leaves room for a 3 MiB file as base64, and JSON nesting to 64 levels. Invalid numbers, request IDs, and messages get protocol errors; over stdio the server recovers at the next line.

Tools run inside the server process by default, which adds a few milliseconds per call. `notesctl mcp serve --isolate` (with or without `--http`) runs each call in a fresh Python process instead: slower, but a misbehaving command can't affect the server, and a call stops after 10 minutes. In both modes, a CLI crash becomes a failed tool result, not a dead server.

### Long-running calls

The server supports the [Tasks extension](https://modelcontextprotocol.io/extensions/tasks/overview), so a slow call doesn't have to hold its request open. When a request declares `io.modelcontextprotocol/tasks` and its tool call takes longer than 10 seconds, the server answers with `resultType: "task"` and a `taskId`, and the work carries on. Faster calls answer normally, and so does every call from an app that didn't declare the extension.

- `tasks/get` returns the task's `status` and, once it is `completed`, the same result the call would have returned. A tool that ran and failed is also `completed`, with `isError: true`. Poll every two seconds (`pollIntervalMs`).
- `tasks/cancel` stops a transcription and any call that hasn't started. A command that may be changing a note always finishes, and the task then reports its result, so you never have to guess whether a write was saved.
- `tasks/update` is accepted and changes nothing, because NotesCTL's tasks never ask for input.
- A result stays available for an hour after the work ends. Tasks live in the server's memory: closing the app, or restarting the Tailscale endpoint, ends them. An unknown task gets `-32602`.
- A `tasks/*` request that doesn't declare the extension gets `-32021`.

### File uploads

The server supports the [Files extension](https://github.com/modelcontextprotocol/experimental-ext-file-uploads), an experimental MCP draft that lets an app send a file without the model copying its bytes. An app that declares `io.modelcontextprotocol/files` sees a `file` argument on the two attachment tools. It fills in the file's `id`, `name`, `mimeType`, `size`, and optional SHA-256 `digest`.

- **Inside the call.** Up to 3 MiB as base64 in `file.data`. This works over stdio and HTTP.
- **As an upload.** Up to 64 MiB, over the Tailscale endpoint only, for an app that also declares `upload`:
  1. The first call carries no bytes. The server answers `resultType: "input_required"` with a `requestState` and an upload address, and runs nothing.
  2. The app sends the file there with `PUT` and its token. The address takes one upload and expires after 30 minutes.
  3. The app repeats the call with the same arguments and the `requestState`. The server checks the size and digest and attaches the file. Each `requestState` works once, so a repeated call can't attach the file twice.

Claude currently sends files this way only to approved servers on the public internet, so it can't send one to your Mac yet. Until it can, use `mac_path` for a file on this Mac or `data_base64` for a small one.

## MCP Apps widget

NotesCTL ships one self-contained MCP Apps widget (`text/html;profile=mcp-app`). Its address, `ui://notesctl/widget-<digest>.html`, changes whenever the widget does, so an AI app that caches widgets loads the new one after an update. It loads nothing from the network and never renders result text as HTML.

- **Note rows** (`notesctl_search`, `notesctl_recent`): title and preview, modified date, folder, and attachment count, with View Note and Open in Notes buttons. The account appears when rows come from more than one, and the pinned and locked columns when a row has that mark.
- **Note document** (`notesctl_show`): the note's Markdown, with Check and Uncheck buttons on non-empty checklist items. A long note scrolls inside the card. When `blocks` was left out, checklist items show without buttons, and a page of a very long note says which part it shows.
- **Edit, add-content, and trash previews**: an Apply button (Move to Recently Deleted for trash) that sends the previewed request, with its exact `revisionBefore`, to the matching apply tool.
- **Everything else**: a readable summary of the JSON. A result that was clipped for size says it was too large to display, not that it was empty.

Copy result copies the output. Run again appears only for read-only tools, so a write can't happen twice. A button that calls a tool sends an ordinary `tools/call` through the app, so the app's own approval step applies. Open in Notes uses `ui/open-link` with an `applenotes://` link.

How an app learns about the widget:

- **Apps that negotiate MCP Apps**, by listing `text/html;profile=mcp-app` in `extensions["io.modelcontextprotocol/ui"].mimeTypes` (quoting, spacing, and extra parameters are fine), get `_meta.ui.resourceUri` on tools and results, the widget in `resources/list`, and rendering hints in `_meta["net.macstories.notesctl/ui"]` on results.
- **Legacy apps that don't negotiate it** get the older flat `ui/resourceUri` and `openai/*` keys, plus the rendering hints.
- **Modern apps that don't negotiate it** get nothing extra.

Unless the widget is off, `resources/read` serves it to any app, with its sandbox policy: a border, no network or resource domains, and permission to write to the clipboard.

### Shrink or hide the widget

Every tool call adds a widget to the conversation. If that takes too much room, change the `mcp.widget` preference in Terminal on the Mac that runs NotesCTL, then quit and reopen the AI app:

```bash
notesctl config set mcp.widget compact    # one line per result
notesctl config set mcp.widget off        # no widget
notesctl config unset mcp.widget          # back to full
```

| Value | What the app shows |
| --- | --- |
| `full` (default) | The whole widget described above. |
| `compact` | One line per result, such as "Found 3 notes for “Lisbon”" or "Created note Weekend in Lisbon". Previews keep the whole widget. |
| `off` | No widget. |

The tools and their results stay the same in all three, so the AI app can still read and quote your notes. One setting covers every app connected to this Mac, including other devices over Tailscale. Only you can change it: `notesctl_run` refuses `config`.

**Compact.** The line names what happened and adds a count, a note title, or the tags or checklist item involved. A failed call is red and gives the error's message, or a general one when that message holds a file path or a command. A batch that partly succeeded says how many notes changed. Long text is cut off at the end of the line. The line has no buttons, so View Note, Open in Notes, Check, and Copy result aren't available there. `notesctl_preview_edit`, `notesctl_preview_add_content`, `notesctl_preview_trash`, `notesctl_preview_batch`, `notesctl_move` with `dry_run`, and any other dry run keep the whole widget, with its Apply button where there is one.

**Off.** The server sends no widget linkage to any app: no `_meta.ui`, `ui/resourceUri`, or `openai/*` keys on tools and results, no rendering hints, and no `profile` or `ui` in `structuredContent`. It leaves `io.modelcontextprotocol/ui` out of its capabilities and the widget out of `resources/list`, and reading the widget's address gets `Resource not found` (`-32602`). Results collected through `tasks/get` follow the same rule. You no longer see previews in a widget, so ask the AI app to describe a change before it applies one.

The server reads the preference on every request, but apps keep the tool list they loaded, which is why they need a restart. A 2026-07-28 app may keep that list for up to an hour. The compact widget has its own address, `ui://notesctl/widget-compact-<digest>.html`, so an app that cached the full one doesn't reuse it. The [ChatGPT workspace](#the-chatgpt-plugin) ignores this preference, and with that plugin the server still offers `io.modelcontextprotocol/ui`.

## Troubleshooting

- `claude mcp list` shows `Failed to connect`: run `notesctl mcp doctor`, which starts the configured command and reports the first error. `notesctl mcp doctor --fix` repairs a stale launcher path.
- Widgets fill the conversation: run `notesctl config set mcp.widget compact` or `off` and restart the app. See [Shrink or hide the widget](#shrink-or-hide-the-widget).
- Claude Desktop shows no tools: quit and reopen it after `notesctl mcp install claude-desktop`.
- Grok Build never asked to install the server: run `notesctl mcp install grok-build --write-config`.
- Grok Build lists NotesCTL twice: it also loads the plugin you installed for Claude Code. Both run the same server, so you can turn off the one marked **Plugin** in **Customize > MCPs**.
- If a tool reports a Capability Host error, call `notesctl_doctor` and follow `capabilityHost.hint`. In Terminal, run `notesctl doctor`. The server never works around the host.
- ChatGPT shows every NotesCTL tool twice: a plain `codex` entry sits next to the plugin. Remove it with `notesctl mcp uninstall codex`.
- `notesctl mcp serve` in Terminal prints a banner and then waits: it is waiting for an app on standard input. Paste an example request from the banner to see it answer, or press Ctrl-C and use `notesctl mcp probe`.
- To see what an app sends, add `--verbose` to the server's arguments in its config, or set `NOTESCTL_MCP_DEBUG=1` in its environment. The server then logs one line per request to its error output, which Claude Desktop keeps in `~/Library/Logs/Claude/mcp-server-notesctl.log`.

To check an installed server against a checkout, see [CONTRIBUTING.md](../CONTRIBUTING.md).

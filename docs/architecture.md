# Architecture

This page explains how NotesCTL is put together: which programs exist, where
they run, and how a command reaches your notes. For what each command does,
see [Commands](commands.md). For the guarantees around writes, see the
[safety model](safety.md).

In short: NotesCTL reads the Notes database in read-only mode, never changes
it with SQL, writes through Notes itself or Apple's NotesShared framework, and
does all protected work inside one signed app that holds the macOS
permissions.

## The pieces

| Piece | What it is | Permissions |
| --- | --- | --- |
| `notesctl` | The command-line tool, written in Python. The command is in `~/.local/bin`; its library, helpers, and Python are in [the private folder](install.md#what-gets-installed) | None |
| NotesCTL Capability Host | A signed app in `~/Applications` that runs protected commands for every local program | Full Disk Access, Automation for Notes, Speech Recognition |
| `notesctl-bridge` | A Swift helper that sends AppleScript to Notes.app for public writes | Used through the host |
| `notesctl-private` | An Objective-C helper that uses Apple's private NotesShared framework for deep writes | Used through the host |
| NotesCTL Link Service | A signed app that opens `notesctl://` paragraph links and runs the link resolver | None |
| NotesCTL Resilient Links | The setup app for self-healing paragraph links | None |
| NotesCTL Setup | The native setup window for Permissions, AI Apps, and Done, built from `notesctl-permissions.swift` | None |
| MCP server | `notesctl mcp serve`, which AI apps start to call NotesCTL's tools | None |

The other helpers are `notesctl-transcribe` (offline transcription),
`notesctl-pencilkit` and `notesctl-paper` (classic and Paper drawings),
`notesctl-paperkit-decode` and `notesctl-paperkit-create` (PaperKit on macOS
27), and `notesctl-pasteboard`, which reads the clipboard and runs only in the
caller, never in the host.

## Where the code lives

| Area | Files |
| --- | --- |
| Command parser and every command | `notesctl/cli.py` |
| Reading and decoding notes | `notesctl/store.py`, `notes_proto.py`, `table_decode.py`, `pencilkit.py`, `paper.py` |
| Sync status for one note | `note_sync.py` |
| Search and export | `search_query.py`, `html_export.py`, `markdown_html.py`, `template_*.py` |
| Capability Host, client and server | `notesctl/read_broker.py`, with `capability_plan.py` and `output_capability_plan.py` (the caller opens files) and `capability_consumer.py` (the host uses them) |
| Host and Link Service launcher | `notesctl-url-handler.swift` (built twice, once per role), `notesctl-python-runtime.c`, `scripts/build_capability_archive.py` |
| Launching a helper from the host | `notesctl/sealed_runtime.py` |
| Public writes | `notesctl-bridge.swift`, `notesctl/bridge.py`; contract in [bridge-contract.md](bridge-contract.md) |
| Deep writes | `notesctl-private.m`, `notesctl/private.py`, `protocol_contract.py`, `compose.py`, `editing.py`; contract in [private-helper.md](private-helper.md) |
| Transcription | `notesctl-transcribe.swift`; see [transcribe-helper.md](transcribe-helper.md) |
| Paragraph links | `paragraph_links.py`, `paragraph_link_native.py`, `resilient_links.py`, `resolver_server.py`, `link_service_runtime.py` |
| MCP server and plugins | `notesctl/mcp/`, `notesctl/mcp_assets/`, `notesctl/workspace.py`, `ui/`, `plugins/` |
| Tailscale services | `tailnet.py`, `services.py`, `template_editor.py` |
| Installer and releases | `install.sh`, `uninstall.sh`, `scripts/` |

Paths without a folder are in `notesctl/`. `cli.py`, `store.py`, and
`notesctl-private.m` are the three large files; start from the command's
handler in `cli.py` and follow it down.

## Compatibility

NotesCTL is tested on macOS Tahoe 26.2 and macOS Golden Gate 27.0. On macOS 26
it decodes notes, runs deep writes after a live probe of the private
framework, manages native tags and smart folders after their own probes,
decodes classic PencilKit drawings, makes paragraph links, transcribes
offline, reads Paper drawings as images, and analyzes SVG files locally.
Section-link chips, PaperKit vector decoding, and Paper authoring use APIs that
exist only on macOS 27.

Diagnostics report this as nine feature objects under `capabilities.features`
and `doctor.features` (with `--verbose`): `coreDeepWrites`, `paragraphLinks`, `paperRasterRead`,
`nativeTags`, `smartFolders`, `sectionLinkChips`, `paperVectorDecode`,
`paperSVGAnalysis`, and `paperAuthoring`. Each has `available`, `osSupported`,
`minimumMacOSVersion`, `requiredHelpers`, `missingHelpers`, `requiredActions`,
`missingActions`, and `reason`; [Install → Compatibility](install.md#compatibility)
explains them.

A helper's handshake lists the actions it understands. Diagnostics mark that
list with `supportedActionsScope: "protocol"`: an action in `supportedActions`
means the helper understands the request, not that the current OS can run it.
That's how macOS 26 reports a healthy core while macOS 27-only features are
unavailable.

## Reading notes

`NotesStore` opens the Notes database, `NoteStore.sqlite`, in read-only mode
(`mode=ro`) and checks its tables before it reads anything. Note bodies are
gzip-compressed protocol buffers. `notes_proto.py` decodes them into blocks
(text, headings, checklists, lists, tables, formatting, links, and attachment
references), and every output format, from JSON to Markdown and HTML, renders
those same blocks. Locked notes expose only their metadata: no body, and no
attachment files. Bodies decode only up to 16 MiB and 100,000 lines; past that
a note reads as empty, with unknown counts. A table decodes only up to 1,000
rows, 1,000 columns, 10,000 cells, and 4 million characters of cell text; past
that only the table is unavailable, and the rest of the note still reads.

`pencilkit.py` decodes classic PencilKit drawings on both systems. A Paper
drawing always has an image fallback. On macOS 27, the PaperKit decoder also
recovers its ink, color, and width, typed shapes when PaperKit exposes them,
and the exact rectangles and paths of the fallback PDF. It never invents
geometry from bytes it cannot decode. On macOS 26, a Paper drawing can carry
an older embedded PKDrawing, which NotesCTL may recover as strokes and report
as `vectorDecode: "strokes-only"`, `decodePath: "legacy-pkdrawing-reference"`,
and `bestEffort: true`. That result does not make
`paperVectorDecode.available` true.

## The Capability Host

macOS grants permissions per app. Instead of asking you to give Full Disk
Access to Terminal, Python, and every AI app, NotesCTL keeps the permissions
in one signed app and sends protected work to it.

**How a command reaches it.** The LaunchAgent
`net.macstories.notesctl.read-broker` starts the host at login, keeps it
running, and gives it Interactive process priority. The host listens on a Unix
socket, `~/Library/Application Support/NotesCTL/read-broker.sock`, that only
your user can open (mode `0600`, in a `0700` folder). When you run a protected
command, `notesctl` parses it and sends it over the socket as one `run`
request with Capability Host protocol 5. The host runs one command at a time.

**What runs where.** `completion`, `config`, `doctor`, `help`, `mcp`, `onboard`,
`permissions`, `template`, and `url-handler` run in your own process. `doctor`
uses the host's `status` operation to summarize readiness and permissions.
With `--verbose`, it also checks local helpers, build information, and
services. The setup window uses `permissionStatus` and `requestPermission`.
These operations carry no note content.
`permissions restart-host` runs `launchctl kickstart -k` from the client, and
the host refuses it. Paragraph-link commands keep their setup, registry, and
Tailscale work in the client and send the host one narrow request. `paper
--analyze-svg` runs in the client. Everything else runs in the host: reads,
public and deep writes, attachments, exports, Paper, transcription, and
launching or restarting Notes.app. A custom database path
(`NOTESCTL_STORE_PATH` or `NOTESCTL_STORE_DIR`) always runs directly, and so
does `NOTESCTL_CAPABILITY_HOST=direct`.

**Files cross as open files, not paths.** The host never sees your working
directory or a file path. Before it connects, `notesctl` opens each input file
(refusing symlinks), creates staging files for outputs, and passes them over
the socket as open file descriptors (`SCM_RIGHTS`). Named templates are read
and checked in the client, so the host never reads the template folder. After
the host succeeds, the client moves outputs into place. Outputs are
create-only: an existing file returns `output_exists` and stays as it was.

**What it accepts.** The host checks the caller's user ID, the request's shape
and size, and every file descriptor, and it runs only commands that the CLI's
own parser accepts, against the live Notes database. It never accepts an
executable, an interpreter, environment variables, a shell command, or another
database.

**Deep writes carry their contract.** A command that can reach
`notesctl-private` adds the client's private contract, the protocol version
and its required actions, to the `run` request. The host refuses the request
with `private_protocol_mismatch` unless the contract equals its own. So a
client and a host from different versions fail before any write, in one
request, with no separate status request first.

**How it starts.** The host app contains no general Python interpreter. Its
Swift launcher checks the app's signature and records its CDHash, the
fingerprint macOS uses to identify signed code. It then starts a fixed C entry
point, which checks the app again and runs one Python archive embedded in its
own executable (in the `__TEXT,__nctl_pyz` section) from an anonymous file
descriptor. Python runs isolated, with a standard library that ships inside the
signed app. The Link Service is built from the same Swift source with a
different role and archive, and it contains no protected helpers.

**Before every request.** Before each protected operation, the host verifies
its installed bundle in-process with Security.framework. That's the same check
as `codesign --verify --deep --strict`, plus a match against the CDHash it
started with. If the app changed on disk, the request fails.

**One process is kept ready.** Each command runs in its own Python process,
which exits when the command ends. Starting that process takes longer than most
commands, so the host starts the next one early and lets it wait. The waiting
process has loaded NotesCTL's code and asked the write helper for its protocol
version. It has no arguments, note data, open database, client files, or client
environment. It gets its command only after the check above passes, runs that
one command, and exits. It also exits when the host does. A command that brings
open files from the client always gets a new process.

The C entry point unpacks its embedded archive again for every process, so two
processes that start together never share a read position. A source build made
with `NOTESCTL_CAPABILITY_PYTHON` has no such entry point. There, the host
copies the archive for each process from the descriptor it runs from itself, to
a file that is unlinked before anything is written to it.

**One build for any account.** A signed bundle can't be edited for each user,
so the apps contain no home-folder paths. Their resources hold two sentinels
instead: `bundled` names the Python inside the app, and `portable-user` means
"derive this path from the account's home folder." A source build for a custom
`PREFIX` stores that prefix's absolute paths.

### Sealed native-child execution

When a hosted command needs a native helper (bridge, private, transcription,
PencilKit, or Paper), the host accepts only that helper's exact path inside its
own `CapabilityRuntime` folder. It records the file identities of the helper
and the host executable, verifies the bundle and CDHash again, rechecks both
identities, and starts the helper at once. `notesctl-private` repeats the same
checks with Security.framework before it starts the nested PaperKit
executable.

One narrow race remains, and NotesCTL accepts it. The final check and the
operating system's launch by pathname are not one atomic step. A process
running as your user that can replace files inside the app could try to swap a
helper in that interval and have it run with the host's permissions. Closing
it would take a root-owned, immutable installation, helpers that run
in-process or as long-running native services, or an operating-system call
that launches an already-verified file descriptor.

Any process running as your macOS user can ask the host to run the full
protected command set. That's the design: the host spares each agent its own
permissions, but it isn't a security boundary between your own processes. See
[SECURITY.md](../SECURITY.md).

## Writing notes

NotesCTL has two write paths. Both are small helpers that take one JSON
request and return JSON.

**Public writes** go through `notesctl-bridge`, which asks Notes.app to act
through AppleScript. Before any write, the client checks the bridge's protocol
(version 2) and its 11 actions, and it fails closed on a mismatch. The bridge
creates notes and folders, appends, prepends, moves, deletes, and imports
Markdown. Plain `create` can fall back to `osascript`. The
[bridge contract](bridge-contract.md) has the details.

**Deep writes** go through `notesctl-private`, which loads Apple's private
NotesShared framework at runtime (with `dlopen`) and edits notes the way Notes
does, through its own Core Data context and native text objects. A
protocol-version-21 handshake and a fixed list of 29 actions bound what it
accepts. Changing an existing note takes a dry run that returns a revision and
an apply that must present it; the helper saves once and verifies the result
in a fresh context. These APIs are unsupported and can break in any macOS
update, so `capabilities` probes them first. With a custom database path, the
helper writes only inside that database's folder, never to the live Notes
library. [Deep writes](deep-writes.md) and the
[private helper contract](private-helper.md) have the details.

**Sync receipts** are built in Python around a guarded deep write.
`note_sync.py` reads the note's sync counters and server revision before the
helper runs, reads them and the content again afterwards, and encodes them in
`syncReceipt`. The receipt is stateless, so nothing is stored. `sync-status
--wait` polls the database inside the command, which holds the Capability
Host for up to 30 seconds. See
[Sync status for one note](commands.md#sync-status-for-one-note).

**Transcription** uses `notesctl-transcribe`, which transcribes one audio file
on the Mac with Apple's Speech framework. It only reads, so it's the one
command the host stops when its caller disconnects. **Paper authoring** on macOS 27
sends a bounded, normalized drawing, never raw SVG, through `notesctl-private`
to the sealed `notesctl-paperkit-create` executable; see
[SVG to Paper](svg-to-paper.md).

## Paragraph-link paths

`paragraph-link create` returns a direct `applenotes://` URL by default. It
needs no service but can't recover if Notes changes the paragraph's internal
ID. Resilient links add a registry in `~/Library/Application Support/NotesCTL`
that stores each anchor's note, paragraph ID, text, and neighbors, so a link
can heal after the paragraph changes.

The Link Service owns the `notesctl://paragraph/<UUID>` URL scheme. macOS
launches it when you click one; it checks the URL, asks the Capability Host for
the Notes lookup, opens the fresh `applenotes://` URL, and quits. The optional
resolver is the same app in resolver mode, started by the LaunchAgent
`net.macstories.notesctl.resolver` only after setup succeeds. It listens on
`127.0.0.1:9391`, and Tailscale Serve publishes it to your tailnet on HTTPS
port 9390. Its pages contain no note titles or text.

In both cases the client does the orchestration (setup, Tailscale, the
registry) and sends the host one narrow request for the paragraph lookup and
repair. [Paragraph links](paragraph-links.md) covers setup and healing.

## AI apps

`notesctl mcp serve` is an MCP server (MCP, the Model Context Protocol, is the
standard AI apps use to call tools). It speaks JSON-RPC over standard input and
output, and AI apps start it themselves. Each tool runs the same CLI code
in-process, so protected work still goes through the Capability Host. The
server fits a note that is too large for one tool result in
`notesctl/mcp/results.py`, after the CLI has returned all of it.
`notesctl mcp install tailscale` adds a second way in for your other devices:
the LaunchAgent `net.macstories.notesctl.mcp-http` serves the same tools on
`127.0.0.1:7363`, and Tailscale Serve publishes them at
`https://<mac>.<tailnet>.ts.net/notesctl` behind a bearer token, or on another
port chosen with `--https-port`.

Apps that support MCP Apps draw each result with one HTML page,
`notesctl/mcp_assets/notesctl-widget.html`. `notesctl/mcp/apps_metadata.py`
builds every link to that page and reads the `mcp.widget` preference on each
request. `compact` serves the same page, marked for its one-line layout, at an
address of its own, because apps cache a page by its address and some drop the
hints sent with a result. The page decides from the tool and its arguments
whether a result is a preview that stays full. `off` sends no links at all.
See [Shrink or hide the widget](mcp.md#shrink-or-hide-the-widget).

The ChatGPT plugin ships inside the Capability Host, so it always matches the
installed build. Its workspace is a React app from `ui/`, built into one HTML
file, and its read-only queries (`workspace.py`) run in the host. See the
[MCP server](mcp.md) and [the ChatGPT plugin](codex-plugin.md).

## Tailnet services

Two optional services use Tailscale, a private network for your own devices:
the Markdown template editor and the paragraph-link resolver. Both bind only
to `127.0.0.1`. `tailnet.py` publishes them with Tailscale Serve, never
Funnel, so nothing reaches the public internet. It refuses a non-loopback
target and a port that's already serving something else, and it withdraws only
routes that still point at NotesCTL's own services. The `tailnet.auto-serve`
preference runs the editor as a LaunchAgent on `127.0.0.1:9393`, published on
`tailnet.editor-port` (default 9392). See
[Markdown templates → Tailnet service](markdown-templates.md#tailnet-service).

## Installer and releases

**Building.** `scripts/build_payload.sh` compiles every helper, assembles the
three apps, and signs them with `scripts/sign_payload.py`. Signing goes inside
out (helpers and libraries first, the app last) and never uses `--deep`.
Every build gets the hardened runtime, so macOS ignores `DYLD_*` variables
that would load another library into the Capability Host. A signature with no
Team ID (local or ad hoc) also gives the three Python interpreters
`com.apple.security.cs.disable-library-validation`, because library validation
would otherwise reject the app's own Python library. Otherwise only
`notesctl-bridge`, `notesctl-private`, and the host's main executable carry an
entitlement, and it's the Apple Events one. The result is a payload folder
with a `distribution.json` that describes it.

**Installing.** `install.sh` installs a payload in six steps: verify, prepare,
stop, install, start, and check. With `--from-source`, it builds the payload
from the checkout first. With no option, `scripts/download_release.sh` downloads
the latest release, checks its signature, and runs `--prebuilt` with it.
With `--prebuilt`, it verifies `Install NotesCTL.app` and hands over to the
payload's own `install.sh`. It stages files next to their destinations, stops
the services once, publishes every path with rollback, then starts the host and
checks that it answers. It then refreshes already-enabled Codex and Claude Code
plugins from the new host. `NOTESCTL_PROGRESS=1` prints machine-readable
`@@notesctl step` lines for scripted callers.

**The installer app.** `notesctl-installer.swift` is a small AppKit launcher.
It opens a temporary Terminal command that verifies the complete signed app
before running `scripts/install-from-dmg.sh` with a minimal environment. The
payload stays inside the app, so macOS App Translocation does not break it.
The Terminal script handles PATH and signing-migration choices, then runs
`notesctl onboard`. `notesctl-permissions.swift` is the native setup window
for Permissions, AI Apps, and Done.

**Releases.** `scripts/build_distribution.py` builds a portable payload for
Apple silicon, signed with Developer ID. It audits the payload (no home-folder
paths; every binary arm64, hardened, timestamped, and signed by team
4W35M4UN6R, with the expected entitlements and minimum macOS), wraps it in
`Install NotesCTL.app`, and signs the app last.
`scripts/notarize_distribution.sh` notarizes and staples the app, puts it alone
on `NotesCTL-arm64.dmg`, then signs, notarizes, and staples the disk image.
[CONTRIBUTING.md](../CONTRIBUTING.md#build-a-release) has the commands.

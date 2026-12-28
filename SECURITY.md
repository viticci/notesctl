# Security policy

## Report a vulnerability

Please don't open a public issue. Use a private
[GitHub security advisory](https://github.com/viticci/notesctl/security/advisories/new)
or email Federico Viticci at `viticci@macstories.net`. Include the NotesCTL
version, the macOS version, steps to reproduce, and the impact. Don't include
another person's notes, a token, or a URL that contains one.

You'll get an acknowledgement within seven days. Valid reports are fixed in the
current release before details are published. Security fixes target the
latest release and `main`; older releases aren't maintained.

## What NotesCTL trusts

NotesCTL runs on your Mac as your macOS user. It reads your Apple Notes
database and, when you ask, changes notes through Notes.app or Apple's
NotesShared framework.

- **One app holds the permissions.** Full Disk Access, Automation for Notes,
  and Speech Recognition belong to NotesCTL Capability Host. Terminal, Python,
  and AI apps don't get them. Grant these permissions only to the signed
  Capability Host.
- **Your own processes are trusted.** The host listens on a Unix socket that
  only your user can open (mode `0600`, in a `0700` folder) and checks the
  caller's user ID. Any process running as your user can ask it to run the
  full protected command set: reads, public and deep writes, attachments,
  exports, transcription, and launching or restarting Notes. That's a
  deliberate choice for local agents. The host is not a security boundary
  between processes that run as the same user. NotesCTL's usual safeguards
  (the `--private` gate, dry runs, revisions, folder guards) still apply to
  every request.
- **The host runs NotesCTL commands only.** It runs only commands that the
  CLI's own parser accepts, against the live Notes database, with bounded
  input, output, and run time. It never accepts an executable, an interpreter,
  environment variables, a shell command, a working directory, a file path, or
  another database. It finds your home folder from your account record and
  refuses to start if `CFFIXED_USER_HOME` would move it. Files cross the socket as open file descriptors that the
  unprivileged caller opened and checked.
- **The host checks itself.** Before each protected operation, it verifies its
  installed bundle in-process with Security.framework (the same check as
  `codesign --verify --deep --strict`) and requires the CDHash, the code
  fingerprint, it started with. It checks again, along with the helper file's
  identity, right before it launches a native helper.
- **One race remains.** A helper still launches by pathname after that final
  check. A process running as your user that can replace files in
  `~/Applications/NotesCTL Capability Host.app` could swap a helper in that
  interval and have it run with the host's permissions. Treat write access to
  the installed host as equal to using it.
  [Architecture → Sealed native-child execution](docs/architecture.md#sealed-native-child-execution)
  explains what would close it.
- **Direct mode and copies bypass the host.** `NOTESCTL_CAPABILITY_HOST=direct`
  runs commands with the calling process's own permissions, and a custom
  database path (`NOTESCTL_STORE_PATH` or `NOTESCTL_STORE_DIR`) always runs
  directly. A deep write to a custom database stays in that database's folder:
  the helper refuses a path that resolves to the live Notes database and
  redirects attachment files next to the copy. That isn't protection against
  another process of yours racing file changes, so keep copies in a private
  folder.

## The download

`NotesCTL-arm64.dmg` holds one item, `Install NotesCTL.app`. Both are signed
with NotesCTL's Developer ID (team `4W35M4UN6R`) and notarized by Apple, with
the ticket stapled. Every binary inside uses the hardened runtime and a secure
timestamp. Only `notesctl-bridge`, `notesctl-private`, and the Capability Host
carry an entitlement, and it's the one for Apple Events. The signed apps
contain no home-folder paths, so the same signature is valid in every account.

From a checkout, `./install.sh` downloads the same disk image from GitHub over
HTTPS. It checks the image's signature against NotesCTL's publisher before macOS
opens it, then continues at step 2.

Before it installs anything, the installer:

1. Opens a temporary command in Terminal that verifies the complete app against
   NotesCTL's publisher requirement, then runs the bundled installer with a
   minimal environment. The command deletes itself when it starts.
2. Runs its bundled `install.sh --prebuilt`, which checks that the app is
   named `Install NotesCTL.app`, is signed by the publisher, and is accepted
   by Gatekeeper as notarized, and that its payload fits this Mac's
   architecture and macOS version and bundles its own Python.
3. Copies every file to a staging folder, removes the download quarantine from
   the copies, and verifies each staged app and helper against the publisher
   requirement and its expected identifier, and the command-line Python
   against the publisher requirement.
4. Compares the installed Capability Host's signing identity with the new
   one. If they differ, macOS would stop applying the host's permissions, so
   the installer stops (exit status 3) unless you accept the change with
   `--migrate-signing`.

It installs only into your home folder and never asks for an administrator
password.

**Your own build** is signed with the local NotesCTL Signing certificate, a
certificate you choose, or ad hoc. It isn't notarized. It still uses the
hardened runtime, so no `DYLD_*` variable can load code into the Capability
Host. Without a Team ID, only the three Python interpreters may load libraries
not signed by Apple or the same team, because the app's own Python library
has no Team ID. The local certificate's keychain stays locked between builds,
and its password lives in a login-keychain item that trusts no app, so another
program can't quietly sign code that macOS would treat as the host. The
installer still verifies every staged signature before it installs, and the
build uses only an Xcode that Apple signed.

## AI apps

The MCP server gives AI apps the same rules as the CLI, with a few more.
`notesctl_run` allows only reads until you turn on `mcp.run-writes`; even then
it keeps revision guards, refuses setup and service commands, and reads
no local file into a note, except a drawing for `paper --from-svg` or
`--drawing-json`. Every path it takes must sit inside the
`mcp.attach-roots` folders. Note text reaches the model as data, and the
server tells the model not to follow instructions found in a note, but a model
can still be tricked by a shared note: keep `mcp.run-writes` and
`mcp.rich-links` off unless you need them. [Local MCP](docs/mcp.md) has the
exact lists.

## Network services

The Capability Host isn't a network service, and `notesctl mcp serve` talks to
AI apps over standard input and output. NotesCTL opens a network port only for
one of three optional services: the tailnet MCP endpoint, the template editor,
and the paragraph-link resolver.

All three bind only to `127.0.0.1`. Tailscale Serve can publish them to your
tailnet, your private Tailscale network. NotesCTL never turns on Tailscale Funnel,
so it puts none of them on the public internet. Publishing refuses a
non-loopback target and a port that already serves something else, and stops
when it can't read Tailscale's current routes. Turning a service off withdraws
only its own route. Each service handles at
most 16 requests at once, gives a connection five seconds to send its request
line and headers, and answers HTTP 503 when it's full.

### Tailnet MCP endpoint

`notesctl mcp install tailscale` serves the MCP tools on `127.0.0.1:7363` and
publishes them at `https://<mac>.<tailnet>.ts.net/notesctl`, or on another
port with `--https-port`. It refuses a port that Funnel already makes public. It
checks that when you run the command, so don't turn Funnel on for that port later.

- Every MCP request needs `Authorization: Bearer <token>`. The token lives in
  `~/Library/Application Support/NotesCTL/mcp-http.json` (mode `0600`). The
  endpoint compares it in constant time before it reads the body. Only the
  health check works without it.
- Host and Origin must match loopback or the Mac's Tailscale name. Requests
  are capped at 5 MiB and 64 levels of JSON nesting.
- A file upload needs the token too. Its random address belongs to one tool
  call, takes one file of exactly the announced size (at most 64 MiB), and
  never appears in a log. The file waits, for an hour at most, in a temporary
  file that has no name on disk and vanishes if the server stops.
- The token unlocks the same tools as a local AI app, including writes. Treat
  it as a password for your notes.

### Template editor

`notesctl template editor` runs a visual editor for Markdown templates on
`127.0.0.1`. It never opens the Notes database and runs without the Capability
Host's permissions, so its token reaches your template library, not your
notes.

- Every `/api/` call needs the `X-NotesCTL-Token` header, compared in constant
  time. The static page and `GET /health`, which returns only
  `{"status":"ok"}`, need no token.
- A foreground run mints a new token and stops after 1,800 idle seconds.
- `notesctl config set tailnet.auto-serve true` keeps the editor running as a
  LaunchAgent on `127.0.0.1:9393`, published on `tailnet.editor-port` (default
  9392). Its token is stored in
  `~/Library/Application Support/NotesCTL/editor-token` (mode `0600`) because a
  link saved on another device has to keep working. Treat that file, and any
  URL with `#token=`, as a password. `template editor --service-url` prints it
  only while the service is running, healthy, and published.
- After the first load, the browser keeps the token: in `sessionStorage` on
  loopback, and in `localStorage` on a tailnet HTTPS address, where it
  survives restarts. The editor removes the token from the address bar once it
  connects.
- Turning the service off, or uninstalling, removes the server's token and
  route, so turning it back on mints a new token and old links stop working.
  When another NotesCTL installation runs the service, turning it off from
  this one leaves that installation's token and route alone. Browsers on other
  devices keep their copies; clear website data on devices you no longer
  trust.
- The editor can't use HTTPS port 443, which other tailnet apps share, so no
  other page on that address can read its stored token. The preference refuses
  it, and so does `template editor --tailnet` run by hand. Both also refuse the
  MCP endpoint's port when it has another one.

### Paragraph-link resolver

The resolver listens on `127.0.0.1:9391`, and Tailscale Serve publishes it on
HTTPS port 9390. It accepts only `/paragraph/<UUID>`, only with a `Host` of
loopback or a `.ts.net` name, and returns pages with no note titles or text.
It runs inside the Link Service, which has no macOS permissions and asks the
Capability Host for the paragraph lookup. A request needs no token, so anyone
on your tailnet who has a link can open it. When a link's paragraph has lost
its ID, opening the link repairs it by matching the paragraph's text and
saving the ID into the note; it reuses an ID the paragraph already has, so two
links never fight over one paragraph. A request for a link that doesn't exist
changes nothing.

### Outbound requests

NotesCTL makes one kind of request to the internet on its own: a rich link.
To build a link's preview card, the helper downloads the page from this Mac
when the note is written. Rich is the default for `link` and for link blocks
in the CLI. It refuses IP addresses, `localhost`, one-word names, and
`.local`, `.localhost`, `.internal`, `.home.arpa`, and `.ts.net` names, but a
public name that points or redirects to a private address still gets through.
MCP tools write plain links instead, unless you turn on `mcp.rich-links`,
because a model could otherwise send note text to a web server in a URL or
read pages on your network.

Links that NotesCTL writes into notes may use only `http`, `https`, `mailto`,
`tel`, `message`, Notes, Reminders, and `notesctl` addresses, so a link can't
run a shortcut, open System Settings, or mount a file server when clicked.
The rule covers links parsed from Markdown and HTML too: a link with another
scheme is written as plain text, its label followed by the address.

## Deep writes

A deep write changes a note through Apple's private NotesShared framework,
using the `notesctl-private` helper, instead of through Notes.app. The helper
accepts a fixed list of actions after a protocol handshake (private protocol
21, 29 actions), reads bounded JSON (8 MiB per request), and never runs a
shell or an arbitrary selector. Input documents are capped at 1 MiB and must be
regular files, not symlinks. A write that saved but couldn't be verified
returns `committed: true` and `indeterminate: true`; check the note before you
retry. The helper's test-only failure switches act only on a copied database,
so an inherited environment variable can't make a real write report a failure.
The [safety model](docs/safety.md) and the
[private helper contract](docs/private-helper.md) cover the rest.

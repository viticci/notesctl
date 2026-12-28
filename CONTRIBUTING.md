# Contributing to NotesCTL

NotesCTL is a macOS-only project. Bug reports and focused pull requests are
welcome. Report security problems privately; see [SECURITY.md](SECURITY.md).

[Architecture](docs/architecture.md) explains how the pieces fit and
[where the code lives](docs/architecture.md#where-the-code-lives).

## Set up

You need macOS 26 or later, Apple's Command Line Tools, Python 3.13 or newer,
and [`uv`](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/viticci/notesctl.git
cd notesctl
uv sync --locked
uv run pytest -q
```

The full suite takes 7 to 9 minutes. It never reads or writes your Notes
library; it uses the synthetic stores and fixtures under `tests/`. When you
work on one area, run its whole test file first (or
`uv run pytest --collect-only`) instead of guessing a renamed test's name.

Before you ask for review, run the checks CI runs:

```sh
sh -n install.sh
sh -n uninstall.sh
sh -n scripts/bootstrap_python.sh
sh -n scripts/build_payload.sh
sh -n scripts/build_installer_app.sh
bash -n scripts/notarize_distribution.sh
python3 -m py_compile scripts/sign_payload.py scripts/local_signing.py \
  scripts/build_distribution.py
node --check notesctl/template_editor_assets/app.js
node --test ui/test.mjs
uv run ruff check notesctl scripts tests
uv run pytest -q
uv build
```

`ruff check` is the lint gate. `ruff format --check` is not a release gate,
because the tree isn't formatted to a baseline yet. CI skips
`tests/mcp/test_widget_contract.py`, so run it yourself when you change the
MCP widget. CI also compiles the native sources and installs the result into
a temporary folder; `.github/workflows/ci.yml` has every step.

The ChatGPT workspace is a React app in `ui/`, built into
`notesctl/mcp_assets/notesctl-workspace.html`. Run `npm ci`, `npm run check`,
`npm test`, and `npm run build` with `--prefix ui`; `npm run dev --prefix ui`
builds a demo library you can open in any browser.
[The ChatGPT plugin guide](docs/codex-plugin.md#for-maintainers) explains the
plugin fingerprint the build updates.

## Native helpers and the Capability Host

Changes to the Capability Host, the Link Service, their embedded Python
archives, or the private helper need the native gate that CI runs. It builds
both app roles for macOS 26 with their own archives, proves that each
executable carries its archive section, builds the private helper, and runs
the full suite against it. It doesn't build the macOS 27 PaperKit helpers, and
neither does CI, whose runner is macOS 26: compile those on a macOS 27 Mac
(`./install.sh --from-source` does it).

```sh
native_build=$(mktemp -d /tmp/notesctl-contributor.XXXXXX)
trap 'rm -rf "$native_build"' EXIT
NATIVE_ARCH=$(uname -m)
COMMON_MACOS_TARGET="$NATIVE_ARCH-apple-macosx26.0"

python3 -I -S scripts/build_capability_archive.py --role host \
  --package-dir notesctl --output "$native_build/capability-host.pyz"
python3 -I -S scripts/build_capability_archive.py --role link-service \
  --package-dir notesctl --output "$native_build/link-service.pyz"

swiftc -target "$COMMON_MACOS_TARGET" -O -D CAPABILITY_HOST \
  -framework Foundation -framework AppKit \
  -framework CoreServices -framework Speech -framework Security \
  -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __nctl_pyz \
  -Xlinker "$native_build/capability-host.pyz" \
  -o "$native_build/NotesCTL Capability Host" notesctl-url-handler.swift
swiftc -target "$COMMON_MACOS_TARGET" -O -D LINK_SERVICE \
  -framework Foundation -framework AppKit \
  -framework CoreServices -framework Security \
  -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __nctl_pyz \
  -Xlinker "$native_build/link-service.pyz" \
  -o "$native_build/NotesCTL Link Service" notesctl-url-handler.swift

for role in "NotesCTL Capability Host" "NotesCTL Link Service"; do
  otool -l "$native_build/$role" | awk '
    $1 == "sectname" && $2 == "__nctl_pyz" { found = 1 }
    END { exit(found ? 0 : 1) }
  '
done

clang -target "$COMMON_MACOS_TARGET" -fobjc-arc -O \
  -Wall -Wextra -Werror -Wno-unused-parameter \
  -framework Foundation -framework AppKit -framework CoreData \
  -framework LinkPresentation -framework PencilKit -framework PaperKit \
  -framework Security \
  -sectcreate __TEXT __info_plist notesctl-pencilkit-Info.plist \
  -o "$native_build/notesctl-private" notesctl-private.m

NOTESCTL_PRIVATE_TEST_HELPER="$native_build/notesctl-private" uv run pytest
```

Do not link NotesShared directly; the helper loads it at runtime.

**The native regression suite.** `tests/test_private_integration_regressions.py`
runs the helper you built against a brand-new Notes database that NotesShared
creates in a temporary folder. `tests/native_fixture_helper.m` seeds it with
one account (`seed_store`). The suite needs no Notes library and no Full Disk
Access, never touches yours, and runs in CI. Without
`NOTESCTL_PRIVATE_TEST_HELPER` it skips. Its tests for section links and
divider lines need macOS 27 and skip on macOS 26.

Installer and app-role changes also need `tests/test_capability_archive.py`,
`tests/test_capability_host_runtime.py`, and `tests/test_read_broker.py`. They
prove that the two apps carry only their own archive roles and that the host
protocol carries no working directory or file path.

SVG and Paper changes run these together:

```sh
uv run pytest tests/test_svg_import.py tests/test_svg_cli_contract.py \
  tests/test_paperkit_boundary.py tests/test_paperkit_create_limits.py \
  tests/test_release_surface.py
```

Keep the adversarial fixtures in `tests/fixtures/svg/` small. When
normalization, loss classes, or a limit changes, run the eight files in
`examples/svg-showcase/` through the analyzer again. No test may open the live
Notes store or write a real attachment.

## Verify an installed build

After native, installer, or protocol work, install and check the real product:

```sh
./install.sh --from-source
notesctl --version
notesctl doctor --verbose --json
notesctl capabilities --json
notesctl url-handler --json
~/"Library/Application Support/NotesCTL/Client/runtime/bin/python3" scripts/installed_smoke.py --json
notesctl mcp probe --json
~/"Library/Application Support/NotesCTL/Client/runtime/bin/python3" scripts/mcp_smoke.py --json
```

Both smoke scripts need Python 3.13 or newer, so run them with NotesCTL's
private Python; Apple's `/usr/bin/python3` is too old.

- `installed_smoke.py` changes nothing. It checks the Python the installed
  launchers use, the Capability Host and Link Service identities, signatures,
  and embedded archives, the host's command scope, the exact bridge and private
  protocol versions, the feature matrix, file-descriptor output, that
  `recent --json` returns a top-level array, and one matching `show` read. Its
  receipt carries only `showVerified`, never the note identifier. It never
  calls a helper directly.
- `notesctl mcp probe` runs the MCP handshake, `tools/list`, and one
  `notesctl_folders` call in-process, with timings. `mcp_smoke.py` runs the
  installed server against a synthetic store and compares its version, tool
  names, schemas, and annotations with the checkout, so a stale install fails
  even when its version number matches.

**Live smoke scripts** are manual, opt-in, and never run in CI, because their
write modes change your real Notes library:

- `scripts/live_smoke.py` imports the library and bypasses the Capability
  Host. Run it only from a process with Full Disk Access and, for `--write`,
  Notes Automation. `--write` creates and deletes its own note and must not
  change any other.
- `scripts/live_template_smoke.py --execute` creates, exports, and removes
  twenty notes through the CLI; see
  [Markdown templates](docs/markdown-templates.md).

Before a release, also confirm:

1. `doctor --verbose --json` reports Capability Host protocol 5, public protocol 2 with
   all 11 actions, and private protocol 21 with all 29 actions.
2. `helperBuild`, `helpers.paperkitDecode.build`, and
   `helpers.paperkitCreate.build` show separate decoder and creator results. A
   failed decoder probe must not skip the creator's build.
3. `xcode-select -p` prints the same path before and after the install.
4. On macOS 26.2, the core features, Paper image reads, and SVG analysis are
   available, while section chips, PaperKit vector decoding, and Paper
   authoring report `requires_macos_27`. A built PaperKit helper can report a
   skipped `requires_macos_27_runtime` self-test.
5. On macOS 27.0, each PaperKit helper passes its self-test and its feature
   reports `available: true`.
6. Uninstalling from a disposable `PREFIX` removes
   `.notesctl-build-report.json` and its transaction backup.

## Build a release

A release needs Apple silicon, a Developer ID Application certificate for team
4W35M4UN6R in your keychain, Xcode 27 for the PaperKit helpers, and a clean git
tree.

```sh
python3 scripts/build_distribution.py --release \
  --identity "Developer ID Application: Federico Viticci (4W35M4UN6R)" \
  --output dist/1.0.0
scripts/notarize_distribution.sh dist/1.0.0 --asc
```

To set the version, change it in every file listed in `VERSION_SOURCES` in
`tests/test_release_surface.py`, then run `uv lock` and
`npm run build --prefix ui`. The test names any file you missed. The list
includes both plugin manifests, so client caches pick up the update.

If you add or update a package in `ui/`, copy its license into
`notesctl/mcp_assets/THIRD_PARTY_LICENSES.txt`: the workspace ships that code.

`build_distribution.py` refuses an identity from another team and a dirty tree
(`--allow-dirty` makes a trial build). It builds a portable payload, audits
every binary, wraps the payload in `Install NotesCTL.app`, signs the app, and
writes `build-receipt.json`. `notarize_distribution.sh` takes that folder and
either `--asc`, to use the `asc` command's existing sign-in, or the name of a
`notarytool` keychain profile. It notarizes and staples the app, puts it alone
on `NotesCTL-arm64.dmg`, signs, notarizes, and staples the disk image, checks
both with Gatekeeper, and writes `NotesCTL-arm64.dmg.sha256`. Attach both files
to the GitHub release.

The disk-image app only verifies its bundle and opens the installer in
Terminal. NotesCTL Setup (`notesctl-permissions.swift`) owns the native
permission and AI-app setup.
Exercise its screens without touching the live installation with
`sh tests/installer/run-fake-setup.sh "/path/to/NotesCTL Setup"`.
`tests/test_installer_bootstrap.py` covers the Terminal prompts, failure path,
and signing migration with an isolated payload.

Claude's native plugin lives in `plugins/claude-code`; it contains MCP tools
and a Notes skill. The skill is a copy of
`notesctl/mcp_assets/skills/notes/SKILL.md`, which the MCP server also serves:
edit that file, copy it over the plugin's, and `tests/mcp/test_skills.py`
checks that they match. Validate changes with
`claude plugin validate --strict plugins/claude-code`.

## Changing a protocol

The protocol numbers and action lists live in `notesctl/protocol_contract.py`
(Capability Host and private helper) and `notesctl/bridge.py` (bridge). A
change updates all of these together:

- the Python constant and the native helper (`notesctl-private.m` or
  `notesctl-bridge.swift`);
- the matching contract, [docs/private-helper.md](docs/private-helper.md) or
  [docs/bridge-contract.md](docs/bridge-contract.md);
- every other page that states the number or the action count: SKILL.md,
  SECURITY.md, this file, and `architecture.md`, `commands.md`, `install.md`,
  `permissions.md`, and `research.md` in `docs/`;
- the generated CLI help and CHANGELOG.md.

`tests/test_release_surface.py` fails on most stale mentions. An MCP protocol,
catalog, or widget change also updates the handshake, the tool catalog, the
widget resource, and the tests in `tests/mcp`.

## What ships where

- The wheel holds the pure-Python CLI, the MCP server, and the template editor
  and workspace assets. That's enough to read, search, export, analyze SVG,
  and run `notesctl mcp serve`. Plain `create` can fall back to `osascript`;
  other writes need the compiled helpers.
- The source distribution holds everything `install.sh --from-source` needs: the Swift,
  Objective-C, and C sources, the scripts, and the plugin.
- Compiled binaries ship only inside the notarized installer. Never commit them
  or add them to the wheel or source distribution.

## Pull requests

- Keep the public and private write paths visibly separate.
- Add regression tests for logic changes.
- Update the user docs, `docs/mcp.md`, and CHANGELOG.md when behavior changes.
  Examples in `examples/` must stay valid JSON and pass their parser tests.
- Never commit real note content, account identifiers, database snapshots,
  credentials, or compiled helpers.
- Check documentation links with
  `uv run pytest tests/test_documentation_contract.py`. It resolves local
  Markdown links and anchors and checks that every JSON example parses.

## Agents and Git

Agents working on this repository load SKILL.md from the checkout through links
such as `~/.codex/skills/notesctl` and `~/.claude/skills/notesctl`; see
[Install → Agent skill](docs/install.md#agent-skill).

Give each commit trailer its own `-m`, so Git reads it as a real trailer:

```sh
git commit -m "Describe the change" \
  -m "Co-Authored-By: GPT-5 Codex <noreply@openai.com>"
```

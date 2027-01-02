# NotesCTL in Hermes

Hermes is Nous Research's agent. Its MCP catalog (the `optional-mcps/` folder
in the Hermes repository) lists servers that `hermes mcp install <name>` can
set up in one step. [`manifest.yaml`](manifest.yaml) is a catalog entry for
NotesCTL, written for an upstream pull request that has not been submitted
yet.

## What the entry does

It connects Hermes to an existing NotesCTL install; it does not install
NotesCTL. NotesCTL's installer builds and signs the Capability Host, the app
that holds Full Disk Access and Notes Automation for every agent, and you
grant those permissions once with `notesctl onboard`. Do both before you
connect Hermes. Run `notesctl doctor` to check readiness and permissions.
In Hermes, `notesctl_doctor` returns the same summary. Pass `verbose: true`
for the full report.

- **Command.** `~/.local/bin/notesctl mcp serve --client hermes`, the launcher
  the installer writes. Hermes expands the `~`. The launcher runs NotesCTL's
  own Python.
- **Pin.** `transport.version` is the NotesCTL release the entry was checked
  against.
- **Tools.** 14 read tools are on by default: diagnostics, accounts, folders,
  tags, search, recent and incremental listings, one note as JSON or Markdown (long notes in pages), attachment
  metadata, links, tables, stored transcripts, deep links, and sync status. Live
  transcription, the preview tools, and every write tool, including `notesctl_run`, stay off until you
  enable them in the install checklist or with `hermes mcp configure
  notesctl`. Each write that changes an existing note needs its preview tool
  too, so enable them together.

## Use it before it is in the catalog

Install NotesCTL. On a Mac with Apple silicon, download `NotesCTL-arm64.dmg`
from the [latest release](https://github.com/viticci/notesctl/releases/latest)
and open Install NotesCTL. The [install guide](../install.md) covers building
it yourself. Then add the server by hand:

```bash
hermes mcp add notesctl --command ~/.local/bin/notesctl --args mcp serve --client hermes
```

Hermes connects, lists the tools, and asks which to enable. Start a new Hermes
session to load them. Tools, arguments, and the two-step write rules are the
same as in any other client; see [Local MCP server](../mcp.md).

To try the catalog entry locally, copy `manifest.yaml` to
`optional-mcps/notesctl/manifest.yaml` in a Hermes checkout and run
`hermes mcp install notesctl`.

## Check the pin

Run this before each release that moves the pin, and before submitting the
entry upstream:

```bash
python3 scripts/hermes_manifest_check.py
```

It launches the manifest's command, runs the MCP handshake and `tools/list`,
and checks that the server's version equals `transport.version` and that every
default tool exists and is read-only. `--bin PATH` checks another launcher.
The test suite also requires the pin to match the version in
`notesctl/__init__.py`, so a release that changes one must change both.

## Upstream pull request

Submitting is a separate, explicit step. Copy the manifest to
`optional-mcps/notesctl/manifest.yaml` in a fork of
`NousResearch/hermes-agent` and open a pull request with this description:

> **feat(optional-mcps): add NotesCTL for Apple Notes**
>
> Adds `notesctl`, a local MCP server for Apple Notes on macOS
> ([viticci/notesctl](https://github.com/viticci/notesctl), MIT).
>
> - Reads come from the Notes database, read-only, through a signed helper app
>   (the NotesCTL Capability Host) that holds Full Disk Access and Notes
>   Automation. Hermes itself needs no macOS permissions.
> - Changing an existing note takes a preview and an apply, and the apply is
>   refused if the note changed since the preview. Batch moves and trash work
>   the same way, note by note.
> - 14 read-only tools are on by default. Previews and everything that writes
>   stay off until enabled at install time.
> - The entry connects an existing install instead of bootstrapping one,
>   because the installer builds and signs local apps and the user grants
>   their permissions once. `post_install` says how to install it.
>
> **How to test (macOS 26+).** Install NotesCTL (`./install.sh`, then
> `~/.local/bin/notesctl onboard`), then run `hermes mcp install notesctl` and start a new
> session. `notesctl_folders` and `notesctl_recent` should return your data.
> In the NotesCTL repository, `python3 scripts/hermes_manifest_check.py`
> confirms the pinned version and the default tool names against the
> installed server.

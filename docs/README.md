# NotesCTL documentation

Start with the [README](../README.md): what NotesCTL does, how to install it,
and a tour of the ChatGPT workspace.

## Set up

- [Install](install.md): the downloadable installer, building from source,
  updates, and uninstalling.
- [Permissions and health checks](permissions.md): the three permissions,
  the [`doctor` summary and full report](commands.md#doctor), and `capabilities`.

## Use

- [Everyday commands](everyday.md): read, search, export, and write notes.
- [The ChatGPT plugin](codex-plugin.md): the Notes workspace in ChatGPT.
- [MCP server](mcp.md): connect Claude Code, Claude Desktop, Codex, Grok
  Build, and other AI apps, on this Mac or over Tailscale, and the tools they get.
- [NotesCTL in Hermes](hermes/README.md): the Hermes catalog entry.
- [Safety model](safety.md): how NotesCTL protects your notes, and its known
  limits.

## Go deeper

- [Deep writes](deep-writes.md): structured compose, in-place edits, tags,
  smart folders, tables, and attachments.
- [Native automation workflows](automation-workflows.md): the current
  selection, reviewed writes, batch moves and deletes, and attachment fetches.
- [Paragraph links](paragraph-links.md): links to one paragraph, including
  links that heal after edits.
- [Markdown templates](markdown-templates.md): custom Markdown export and the
  visual template editor.
- [SVG to Paper](svg-to-paper.md): turn SVG files into Paper drawings on
  Golden Gate.

## Reference

- [Command reference](commands.md): every command and flag, the JSON
  contract, and the search language.
- [Architecture](architecture.md): how the command, the Capability Host, and
  the helpers fit together.
- [Public bridge contract](bridge-contract.md),
  [private helper contract](private-helper.md), and
  [transcription helper](transcribe-helper.md): the helpers' JSON protocols.
- [Research notes](research.md): other Apple Notes tools, and what the project
  learned about Notes' private frameworks and database.

## Project

- [SKILL.md](../SKILL.md): the manual for AI agents.
- [examples/](../examples/README.md): JSON inputs that the test suite checks.
- [SECURITY.md](../SECURITY.md), [CONTRIBUTING.md](../CONTRIBUTING.md), and
  the [changelog](../CHANGELOG.md).

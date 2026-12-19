---
name: onboarding
description: Set up the NotesCTL desktop plugin and check its local Apple Notes access.
---
Use this plugin's NotesCTL tools. Never route this plugin through a remote adapter.

1. Call `notesctl_doctor` for the setup summary. Check `capabilityHost.ready` before opening the workspace. `capabilityHost.fullReady` also requires both helpers and all three permissions, including optional Speech Recognition. A null permission means unknown. Only NotesCTL Capability Host needs macOS permissions. Never tell the user to grant access to Python, Terminal, ChatGPT, or Codex.
2. If the tool is missing or the summary says NotesCTL needs installing, tell the user to download `NotesCTL-arm64.dmg` from https://github.com/viticci/notesctl/releases, open it, and double-click 'Install NotesCTL'. On an Intel Mac, clone the repository, run `./install.sh` in Terminal, then `~/.local/bin/notesctl onboard`. The plugin starts `~/.local/bin/notesctl`. For setup problems, give the user `capabilityHost.hint` when present. Pass `verbose: true` to `notesctl_doctor` for full diagnostics. Confirm readiness before proceeding.
3. Call `open_workspace`. Ask the user which folder new notes should go to, and tell them to set it in ChatGPT under Plugins → NotesCTL → Default folder. The setting takes the folder's identifier, which `notesctl_folders` lists. You have no tool to change settings.
4. Explain in one sentence that selecting notes and choosing Attach shares only those notes with the conversation. The workspace runs on this Mac only.

If ChatGPT lists every NotesCTL tool twice, a plain Codex connection from an earlier `notesctl mcp install` is left over. `notesctl mcp uninstall codex` removes it and leaves other apps alone.
